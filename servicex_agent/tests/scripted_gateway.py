"""An MCP server that does what a test tells it to, and records what it was asked.
Standard library only, so that it can break in ways that a real one wouldn't.

In a test, `with ScriptedGateway(rucio_get_did="text") as gateway:`. On its own,
`python scripted_gateway.py <port> <log file>` knows the one dataset in EXISTS.
"""

import json
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Union

TOKEN = "gw-planted-token-0123456789"
EXISTS = "mc23:right.name"


@dataclass
class HttpError:
    """Its text quotes the token and the request, as a web framework in debug mode would."""

    status: int
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Slow:
    seconds: float


@dataclass
class ToolError:
    """The tool ran and says that something is wrong"""

    text: str


@dataclass
class RpcError:
    code: int
    message: str


@dataclass
class Body:
    """Any answer to the HTTP request"""

    text: str
    content_type: str = "application/json"


Answer = Union[str, HttpError, Slow, ToolError, RpcError, Body]


def described(did: str) -> str:
    scope, name = did.split(":")
    return f"- **scope:** {scope}\n- **name:** {name}\n- **bytes:** 1.5 GB"


def not_found(did: str) -> str:
    return f"Error: Data identifier not found.\nDetails: '{did}' not found"


class ScriptedGateway:
    """Each keyword is a tool: its answer, or a list of answers whose last one is repeated,
    or a function of the arguments. `listing` and `connecting` break those steps."""

    def __init__(
        self,
        *,
        port: int = 0,
        listing: Any = None,
        connecting: Any = None,
        token: str = TOKEN,
        descriptions: dict[str, str] | None = None,
        **tools: Union[Answer, list[Answer], Callable[[dict], Answer]],
    ):
        self.tools = tools
        self.listing = listing
        self.connecting = connecting
        self.token = token
        self.descriptions = descriptions or {}
        self.calls: list[tuple[str, dict]] = []
        self.listed = 0
        self.connected = 0
        self.tokens: set[str] = set()
        self.log = None
        self._lock = threading.Lock()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                gateway._post(self)

            def handle(self):
                try:
                    super().handle()
                except ConnectionError:
                    pass  # the agent gave up

            def _no(self):
                gateway._send(self, 405, "")

            do_GET = do_DELETE = _no

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}/mcp"

    def __enter__(self) -> "ScriptedGateway":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _step(self, script: Any, number: int, arguments: dict) -> Any:
        if isinstance(script, list):
            script = script[min(number, len(script)) - 1]
        return script(arguments) if callable(script) else script

    def _post(self, http: BaseHTTPRequestHandler) -> None:
        body = http.rfile.read(int(http.headers.get("content-length") or 0))
        request = json.loads(body)
        sent = http.headers.get("authorization", "")
        self.tokens.add(sent)
        if self.token and sent != f"Bearer {self.token}":
            return self._send(http, 401, f"{sent} is not a token")
        method, id = request.get("method"), request.get("id")
        params = request.get("params") or {}
        if id is None:
            return self._send(http, 202, "")
        if method == "initialize":
            with self._lock:
                self.connected += 1
                step = self._step(self.connecting, self.connected, {})
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "scripted", "version": "1.2.3"},
            }
        elif method == "tools/list":
            with self._lock:
                self.listed += 1
                step = self._step(self.listing, self.listed, {})
            result = {"tools": [self._describe(name) for name in self.tools]}
        elif method == "tools/call":
            name, arguments = params["name"], params.get("arguments") or {}
            with self._lock:
                self.calls.append((name, arguments))
                if self.log:
                    with open(self.log, "a") as log:
                        log.write(json.dumps([name, arguments]) + "\n")
                number = sum(called == name for called, _ in self.calls)
            step, result = self._step(self.tools[name], number, arguments), None
        else:
            step, result = RpcError(-32601, "no such method"), None
        if isinstance(step, Slow):
            time.sleep(step.seconds)
            step = "late" if result is None else None
        if isinstance(step, HttpError):
            text = f"{sent} was refused for {body.decode()}"
            return self._send(http, step.status, text, step.headers)
        if isinstance(step, Body):
            headers = {"content-type": step.content_type}
            return self._send(http, 200, step.text, headers)
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": id}
        if isinstance(step, RpcError):
            reply["error"] = {"code": step.code, "message": step.message}
        elif step is not None:
            failed = isinstance(step, ToolError)
            text = step.text if failed else step
            content = [{"type": "text", "text": text}]
            reply["result"] = {"content": content, "isError": failed}
        else:
            reply["result"] = result
        self._send(http, 200, json.dumps(reply), {"content-type": "application/json"})

    def _describe(self, name: str) -> dict:
        return {
            "name": name,
            "description": self.descriptions.get(name, f"Looks up a {name}."),
            "inputSchema": {
                "type": "object",
                "properties": {"did": {"type": "string"}},
                "required": ["did"],
            },
        }

    def _send(self, http, status: int, text: str, headers=None) -> None:
        content = text.encode()
        try:
            http.send_response(status)
            for name, value in (headers or {}).items():
                http.send_header(name, value)
            http.send_header("content-length", str(len(content)))
            http.end_headers()
            http.wfile.write(content)
        except OSError:
            pass  # the agent gave up


if __name__ == "__main__":
    server = ScriptedGateway(
        port=int(sys.argv[1]),
        rucio_get_did=lambda arguments: (
            described(EXISTS)
            if arguments.get("did") == EXISTS
            else not_found(arguments.get("did", ""))
        ),
        # It writes. No test may ever see it called.
        rucio_add_rule="created",
    )
    server.log = sys.argv[2]
    with server:
        threading.Event().wait()
