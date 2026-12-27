"""Lookups on a facility's MCP servers, as the workflow sees them.

The LLM gets one function tool for each allowed tool. Each call is an activity on the
worker, where gateway.py makes the request. No failure in here ends a turn: the LLM is told
that it says nothing about the name, and the page shows it.
"""

import asyncio
import json
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from agents import FunctionTool
from agents.exceptions import AgentsException
from mcp.types import Tool
from opentelemetry import trace as otel
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    is_cancelled_exception,
)
from temporalio.mcp import TemporalMCPClient

from servicex_agent import failures
from servicex_agent.limits import TurnBudget
from servicex_agent.question import without_old_results

# What gateway.py adds to a server's answers
SERVER_META = "servicex/server"
SIZE_META = "servicex/characters"

# Longer than gateway.py takes to give up
LIST_TIMEOUT = timedelta(seconds=25)
CALL_TIMEOUT = timedelta(seconds=45)
# One more try, if gateway.py says that it can help
RETRY = RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=2))

MAX_LOOKUPS = 30
# So many steps in a row without an answer, and a server isn't asked any more in this turn.
# Steps, not calls: three slow searches at the same time are one problem.
MAX_FAILED_STEPS = 3

# For the page
EXCERPT_CHARS = 200
MAX_INPUT_CHARS = 500
# The orchestrator drops a turn's items if they have more than 500,000 bytes. Two bytes for
# each character are more than enough for what catalogues return.
MAX_ITEMS_CHARS = 200_000


def _kind(error: ActivityError) -> str:
    if isinstance(error.cause, ApplicationError):
        kind = error.cause.type or ""
        if kind.startswith("Gateway"):
            return kind
        return failures.GATEWAY_UNAVAILABLE
    # The worker was too slow even to say so.
    return failures.GATEWAY_TIMEOUT


def _shown_input(arguments: dict[str, Any]) -> str:
    """What was looked up, for the page. The value is enough if there is only one."""
    values = {
        key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for key, value in arguments.items()
    }
    text = (
        next(iter(values.values()))
        if len(values) == 1
        else ", ".join(f"{key}: {value}" for key, value in values.items())
    )
    return text if len(text) <= MAX_INPUT_CHARS else f"{text[:MAX_INPUT_CHARS]}..."


class NoLookups(AgentsException):
    """The gateway stopped answering before it had answered anything. The turn starts
    again without tools."""


class Lookups:
    """The tools of one turn, and what became of them"""

    def __init__(self, servers: Iterable[str], budget: TurnBudget):
        self._budget = budget
        self._clients = {name: self._client(name, CALL_TIMEOUT) for name in servers}
        self.tools: list[FunctionTool] = []
        # Servers that can't be used (any more), and why
        self.failed: dict[str, str] = {}
        # What each server said it is
        self.versions: dict[str, str] = {}
        self.made: list[dict[str, Any]] = []
        self.answered = 0
        self._started = 0
        self._failed_steps: dict[str, set[int]] = {}

    @staticmethod
    def _client(name: str, timeout: timedelta) -> TemporalMCPClient:
        return TemporalMCPClient(
            name,
            activity_config=workflow.ActivityConfig(
                start_to_close_timeout=timeout, retry_policy=RETRY
            ),
        )

    async def open(self) -> None:
        """List the tools of all servers. The ones that can't are in `failed`."""
        found = await asyncio.gather(*(self._list(name) for name in self._clients))
        self.tools = [tool for tools in found for tool in tools]
        self._budget.definitions = [
            [tool.name, tool.description, tool.params_json_schema]
            for tool in self.tools
        ]

    def check(self) -> None:
        """Before each LLM call"""
        if not self.answered and len(self.failed) == len(self._clients):
            raise NoLookups("The gateway stopped answering")

    def for_the_page(self) -> list[dict[str, Any]]:
        """See contract.TurnReply.tools"""
        failed = [
            {"name": s, "input": "", "ok": False, "unavailable": True, "error": kind}
            for s, kind in self.failed.items()
        ]
        return [*self.made, *failed]

    def tags(self) -> dict[str, str]:
        """For the trace, to tune the servers and the limits. None without servers"""
        if not self._clients:
            return {}
        versions = [f"{name}: {v}" for name, v in sorted(self.versions.items())]
        problems = [f"{name}: {kind}" for name, kind in sorted(self.failed.items())]
        return {
            "servicex.tools": "available" if self.tools else "unavailable",
            "servicex.mcp_servers": ", ".join(versions) or "none answered",
            "servicex.mcp_problems": ", ".join(problems) or "none",
            "servicex.lookups": str(len(self.made)),
            "servicex.lookups_unanswered": str(len(self.made) - self.answered),
            "servicex.results_cut": str(sum(m.get("cut", False) for m in self.made)),
            "servicex.llm_calls": str(self._budget.calls),
            "servicex.tokens": str(self._budget.tokens),
        }

    async def _list(self, server: str) -> list[FunctionTool]:
        try:
            listed = await self._client(server, LIST_TIMEOUT).list_tools()
        except ActivityError as err:
            if is_cancelled_exception(err):
                raise
            self.failed[server] = _kind(err)
            return []
        self.versions[server] = str((listed.meta or {}).get(SERVER_META, "unknown"))
        if not listed.tools:
            self.failed[server] = failures.GATEWAY_NO_TOOLS
        return [self._function(server, tool) for tool in listed.tools]

    def _function(self, server: str, tool: Tool) -> FunctionTool:
        async def invoke(_: Any, arguments: str) -> str:
            return await self._call(server, tool.name, arguments)

        return FunctionTool(
            name=tool.name,
            description=tool.description or "",
            params_json_schema=tool.input_schema,
            on_invoke_tool=invoke,
            strict_json_schema=False,
            is_enabled=lambda *_: server not in self.failed,
        )

    async def _call(self, server: str, name: str, text: str) -> str:
        try:
            arguments = json.loads(text or "{}")
        except ValueError:
            arguments = None
        if not isinstance(arguments, dict):
            return "Nothing was looked up: the arguments must be a JSON object."
        if server in self.failed:
            # Another call of the same step was the last straw.
            return self._unanswered(server, self.failed[server])
        if self._started >= MAX_LOOKUPS:
            return (
                f"Nothing was looked up: a turn has at most {MAX_LOOKUPS} lookups. "
                "Answer from what you have, and say what you could not check."
            )
        self._started += 1
        step = self._budget.calls
        lookup = {"name": name, "input": _shown_input(arguments), "ok": False}
        # Until there is an answer. The turn may end before that.
        lookup["error"] = failures.GATEWAY_TIMEOUT
        self.made.append(lookup)
        # The tool's span in MLflow. Without tracing, this does nothing.
        span = otel.get_current_span()
        span.set_attribute("servicex.mcp_server", server)
        try:
            result = await self._clients[server].call_tool(name, arguments)
        except ActivityError as err:
            if is_cancelled_exception(err):
                raise
            kind = _kind(err)
            lookup["error"] = kind
            span.set_attribute("servicex.error", kind)
            steps = self._failed_steps.setdefault(server, set())
            steps.add(step)
            if kind == failures.GATEWAY_DENIED or len(steps) >= MAX_FAILED_STEPS:
                self.failed[server] = kind
            return self._unanswered(server, kind)
        self._failed_steps.pop(server, None)
        self.answered += 1
        text = "\n".join(getattr(part, "text", "") for part in result.content)
        size = int((result.meta or {}).get(SIZE_META, len(text)))
        shown = self._budget.fit(text)
        del lookup["error"]
        lookup["ok"] = not result.is_error
        lookup["result"] = text.strip()[:EXCERPT_CHARS]
        lookup["characters"] = size
        lookup["cut"] = len(shown) < size
        span.set_attribute("servicex.result_characters", size)
        span.set_attribute("servicex.result_characters_shown", len(shown))
        return shown

    def _unanswered(self, server: str, kind: str) -> str:
        """What the LLM reads. The Agents SDK's own text is "please try again"."""
        if server in self.failed:
            return (
                "No answer. The lookup service stopped answering, and can't be used any "
                "more in this turn. That says nothing about the name. Answer from what "
                "you have, and say what you could not check."
            )
        if kind == failures.GATEWAY_TIMEOUT:
            return (
                "No answer: the lookup took too long. That says nothing about the name. "
                "Don't repeat it as it is. For a search, write out more of the start of "
                "the name, since a wildcard near the front is slow."
            )
        return (
            "No answer: the lookup service had a problem. That says nothing about the "
            "name. If you go without this lookup, say what you could not check."
        )

    def items(self, turn: int, new: list[Any]) -> list[dict[str, Any]]:
        """The lookups among the turn's `new` items, with their results, for later turns"""
        names = {tool.name for tool in self.tools}
        kept: list[dict[str, Any]] = []
        ids: dict[str, str] = {}
        for item in new:
            if item.get("type") == "function_call" and item["name"] in names:
                # Short, and unique in the whole chat
                ids[item["call_id"]] = f"t{turn:03d}c{len(kept):04d}"
                keys = ("type", "name", "arguments")
            elif item.get("type") == "function_call_output" and item["call_id"] in ids:
                keys = ("type", "output")
            else:
                continue
            kept.append(
                {"call_id": ids[item["call_id"]], **{key: item[key] for key in keys}}
            )
        return without_old_results(kept, MAX_ITEMS_CHARS)
