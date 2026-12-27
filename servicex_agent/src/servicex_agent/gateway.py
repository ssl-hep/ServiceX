"""How the worker reaches a facility's MCP servers, the gateway.

The plugin runs `list_tools` and `call_tool` as activities, so what they return or raise
goes into Temporal's history, and from there to the LLM and the traces. Only this module
has the token. It

- lists and calls the allowed tools and no others, whatever the gateway offers;
- cuts long results before they leave the worker;
- turns every failure into one of the kinds in failures.py. The gateway's own words never
  get out that way: they can quote the token.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, NoReturn

import httpx2
from agents.mcp import MCPServerStreamableHttp
from mcp import MCPError
from mcp.types import (
    INVALID_PARAMS,
    REQUEST_TIMEOUT,
    CallToolResult,
    ListToolsResult,
    TextContent,
    Tool,
)
from temporalio.exceptions import ApplicationError

from servicex_agent import failures
from servicex_agent.config import McpServer, Settings
from servicex_agent.http_errors import retry_after
from servicex_agent.limits import cut_result
from servicex_agent.lookups import SERVER_META, SIZE_META

logger = logging.getLogger(__name__)

# The workflow's timeouts for the activities (lookups.py) are longer than these together,
# so that a slow gateway fails with a kind of ours first.
CONNECT_SECONDS = 10.0
LIST_SECONDS = 10.0
CALL_SECONDS = 30.0
# If the gateway wants us to wait longer than this, the user shouldn't.
MAX_RETRY_DELAY = timedelta(seconds=10)
MAX_DESCRIPTION_CHARS = 5_000


class WatchedClient(httpx2.AsyncClient):
    """Remembers the last message that was refused: `mcp` doesn't pass on the HTTP status.

    `mcp` follows a redirect only if it stays on the same host, so the token and the
    lookups can't go anywhere else.
    """

    failure: httpx2.Response | None = None

    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        try:
            response = await super().send(request, **kwargs)
        except httpx2.HTTPStatusError as err:
            # From a hook that the Agents SDK adds while it connects
            self.failure = err.response
            raise
        # Not for a GET: most servers refuse the stream that `mcp` asks for, which is fine.
        if request.method == "POST" and not response.is_success:
            self.failure = response
        return response


def _find(error: BaseException, kind: type | tuple[type, ...]) -> BaseException | None:
    """`error` or one of its causes, also inside of exception groups"""
    seen, todo = set(), [error]
    while todo:
        error = todo.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, kind):
            return error
        todo += getattr(error, "exceptions", ())
        todo += [e for e in (error.__cause__, error.__context__) if e is not None]
    return None


def _scrub(value: Any, token: str) -> Any:
    """`value` without the token, in case the gateway quotes it"""
    if not token:
        return value
    if isinstance(value, str):
        return value.replace(token, "<token>")
    if isinstance(value, dict):
        return {_scrub(k, token): _scrub(v, token) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(item, token) for item in value]
    return value


class Gateway(MCPServerStreamableHttp):
    def __init__(self, server: McpServer, result_chars: int):
        headers = {"Authorization": f"Bearer {server.token}"} if server.token else {}
        super().__init__(
            params={
                "url": server.url,
                "headers": headers,
                "timeout": CONNECT_SECONDS,
                "sse_read_timeout": CALL_SECONDS,
                "httpx_client_factory": self._http_client,
            },
            name=server.name,
            client_session_timeout_seconds=CALL_SECONDS,
            max_list_pages=20,
        )
        self._server = server
        self._result_chars = result_chars
        self._http: WatchedClient | None = None

    def _http_client(self, headers=None, timeout=None, auth=None) -> WatchedClient:
        self._http = WatchedClient(headers=headers, timeout=timeout, auth=auth)
        return self._http

    async def connect(self) -> None:
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                await super().connect()
            return
        except Exception as err:
            failure = self._failure(err)
        self._fail("connecting", *failure)

    async def list_tools(self, run_context=None, agent=None) -> ListToolsResult:
        """The allowed tools, with the server's name and version in the metadata"""
        self._forget_failure()
        try:
            async with asyncio.timeout(LIST_SECONDS):
                offered = await super().list_tools(run_context, agent)
            allowed = set(self._server.allowed_tools)
            # Not all of it: an output schema, for example, is of no use to the LLM.
            tools = [
                Tool(
                    name=tool.name,
                    description=_scrub(
                        (tool.description or "")[:MAX_DESCRIPTION_CHARS],
                        self._server.token,
                    ),
                    input_schema=_scrub(tool.input_schema, self._server.token),
                )
                for tool in offered
                if tool.name in allowed
            ]
            meta = {SERVER_META: self._reported_version()}
        except Exception as err:
            failure = self._failure(err)
        else:
            if missing := sorted(allowed - {tool.name for tool in tools}):
                logger.warning(
                    "The MCP server %s doesn't offer %s", self.name, ", ".join(missing)
                )
            return ListToolsResult(tools=tools, _meta=meta)
        self._fail("listing the tools", *failure)

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        if tool_name not in self._server.allowed_tools:
            # The workflow only knows the allowed ones, so this never happens.
            raise ApplicationError(
                "the tool isn't allowed",
                type=failures.GATEWAY_DENIED,
                non_retryable=True,
            )
        self._forget_failure()
        try:
            async with asyncio.timeout(CALL_SECONDS):
                result = await super().call_tool(tool_name, arguments)
            return self._result(_text(result), result.is_error)
        except Exception as err:
            wrong = _find(err, MCPError)
            if wrong is not None and wrong.code == INVALID_PARAMS:
                # That's for the LLM to correct.
                return self._result(f"Error: {wrong.message}", True)
            failure = self._failure(err)
        self._fail("a lookup", *failure)

    def _forget_failure(self) -> None:
        if self._http is not None:
            self._http.failure = None

    def _result(self, text: str, is_error: bool | None) -> CallToolResult:
        text = _scrub(text, self._server.token)
        return CallToolResult(
            content=[
                TextContent(type="text", text=cut_result(text, self._result_chars))
            ],
            is_error=bool(is_error),
            _meta={SIZE_META: len(text)},
        )

    def _reported_version(self) -> str:
        info = getattr(self.session, "server_info", None)
        if info is None:
            return "unknown"
        return _scrub(f"{info.name} {info.version}", self._server.token)[:100]

    def _failure(self, err: Exception) -> tuple[str, str, timedelta | None]:
        """Kind, detail for the log, and how long to wait"""
        refused = _find(err, MCPError)
        if _find(err, (TimeoutError, httpx2.TimeoutException)) or (
            refused is not None and refused.code == REQUEST_TIMEOUT
        ):
            return failures.GATEWAY_TIMEOUT, "no answer in time", None
        response = self._http.failure if self._http else None
        if response is not None:
            status = response.status_code
            detail = f"HTTP {status}"
            if status in (401, 403):
                return failures.GATEWAY_DENIED, detail, None
            if status == 429:
                return failures.GATEWAY_BUSY, detail, retry_after(response.headers)
            if status in (408, 504):
                return failures.GATEWAY_TIMEOUT, detail, None
            return failures.GATEWAY_UNAVAILABLE, detail, retry_after(response.headers)
        return failures.GATEWAY_UNAVAILABLE, type(refused or err).__name__, None

    def _fail(
        self, what: str, kind: str, detail: str, wait: timedelta | None
    ) -> NoReturn:
        """Called outside of any `except`, so that the error has no context either."""
        logger.warning(
            "The MCP server %s failed at %s: %s (%s)", self.name, what, kind, detail
        )
        again = kind in (failures.GATEWAY_BUSY, failures.GATEWAY_UNAVAILABLE) or (
            # Listing is quick, so another try is cheap. A search that took too long would
            # take too long again.
            kind == failures.GATEWAY_TIMEOUT
            and what != "a lookup"
        )
        if wait is not None and wait > MAX_RETRY_DELAY:
            again = False
        raise ApplicationError(
            detail, type=kind, non_retryable=not again, next_retry_delay=wait
        )


def _text(result: CallToolResult) -> str:
    parts = [part.text for part in result.content if isinstance(part, TextContent)]
    if not parts and result.structured_content is not None:
        return json.dumps(result.structured_content, ensure_ascii=False)
    if others := len(result.content) - len(parts):
        parts.append(f"[{others} parts that aren't text were left out]")
    return "\n".join(parts)


def factories(settings: Settings) -> dict[str, Callable[[], Gateway]]:
    """What the plugin makes its connections with, by the server's name"""

    def factory(server: McpServer) -> Callable[[], Gateway]:
        return lambda: Gateway(server, settings.limits.tool_result_chars)

    return {server.name: factory(server) for server in settings.mcp_servers}
