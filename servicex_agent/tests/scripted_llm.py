"""A Chat Completions endpoint that says what a test tells it to, and records what it was
asked. Standard library only.

In a test, `with ScriptedLlm("first answer", Status(429), ...) as llm:`. On its own,
`python scripted_llm.py <port> <log file>` answers by words in the last message: `!fail` is
refused once, `!lookup <name>` calls rucio_get_did if it is offered, and everything else
gets a line that says how much of the chat it got.
"""

import json
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Union

KEY = "sk-planted-key-0123456789"


@dataclass
class Status:
    """An HTTP error. Its text quotes the key and the chat, as some providers do."""

    status: int
    code: str = "whatever_the_provider_says"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Raw:
    """Any body with any status"""

    body: Union[str, dict]
    status: int = 200


@dataclass
class ToolCall:
    name: str
    arguments: Union[dict[str, Any], str]
    tokens: Any = 15  # None leaves the usage out


@dataclass
class Text:
    content: str
    finish_reason: str = "stop"
    tokens: Any = 15  # None leaves the usage out
    seconds: float = 0.0
    refusal: Any = None


# A list of calls is one step
Step = Union[str, Status, Raw, ToolCall, list[ToolCall], Text]


def _completion(step: Union[ToolCall, list[ToolCall], Text], model: str) -> dict:
    if isinstance(step, ToolCall):
        step = [step]
    if isinstance(step, list):
        calls = [
            {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": (
                        call.arguments
                        if isinstance(call.arguments, str)
                        else json.dumps(call.arguments)
                    ),
                },
            }
            for call in step
        ]
        message = {"role": "assistant", "content": None, "tool_calls": calls}
        reason, tokens = "tool_calls", step[0].tokens
    else:
        message = {"role": "assistant", "content": step.content}
        if step.refusal:
            message["refusal"] = step.refusal
        reason, tokens = step.finish_reason, step.tokens
    completion = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": reason}],
    }
    if tokens is not None:
        completion["usage"] = {
            "prompt_tokens": tokens - 5,
            "completion_tokens": 5,
            "total_tokens": tokens,
        }
    return completion


class ScriptedLlm:
    """Takes one step per request. The last one is repeated. A step can also be a function
    of the request's body."""

    def __init__(self, *steps: Union[Step, Callable[[dict], Step]], port: int = 0):
        self.steps = list(steps)
        self.requests: list[dict] = []
        self.keys: list[str] = []
        self.log = None
        self._lock = threading.Lock()
        llm = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                llm._answer(self)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"

    def __enter__(self) -> "ScriptedLlm":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def messages(self) -> list[dict]:
        """Those of the last request"""
        return self.requests[-1]["messages"]

    def _answer(self, http: BaseHTTPRequestHandler) -> None:
        body = json.loads(http.rfile.read(int(http.headers["content-length"])))
        with self._lock:
            step = self.steps[min(len(self.requests), len(self.steps) - 1)]
            self.requests.append(body)
            self.keys.append(http.headers.get("authorization", ""))
            if self.log:
                with open(self.log, "a") as log:
                    log.write(json.dumps(body) + "\n")
        if callable(step):
            step = step(body)
        status, headers = 200, {}
        if isinstance(step, str):
            step = Text(step)
        if isinstance(step, Status):
            text = f"{KEY} was refused for {body['messages']}"
            payload: Any = {"error": {"message": text, "code": step.code}}
            status, headers = step.status, step.headers
        elif isinstance(step, Raw):
            payload, status = step.body, step.status
        else:
            if isinstance(step, Text):
                time.sleep(step.seconds)
            payload = _completion(step, body["model"])
        content = payload if isinstance(payload, str) else json.dumps(payload)
        try:
            http.send_response(status)
            for name, value in headers.items():
                http.send_header(name, value)
            http.send_header("content-type", "application/json")
            http.send_header("content-length", str(len(content.encode())))
            http.end_headers()
            http.wfile.write(content.encode())
        except OSError:
            pass  # the agent gave up


def _by_words() -> Callable[[dict], Step]:
    refused: set[str] = set()

    def step(body: dict) -> Step:
        users = [m["content"] for m in body["messages"] if m["role"] == "user"]
        if "!fail" in users[-1] and users[-1] not in refused:
            refused.add(users[-1])
            return Status(400)
        offered = [tool["function"]["name"] for tool in body.get("tools") or []]
        if "!lookup" in users[-1] and "rucio_get_did" in offered:
            name = users[-1].split()[-1]
            if body["messages"][-1]["role"] == "user":
                return ToolCall("rucio_get_did", {"did": name})
            return f"Use {name}"
        earlier = sum(m["role"] == "assistant" for m in body["messages"])
        return f"A scripted answer, after {earlier} earlier ones."

    return step


if __name__ == "__main__":
    server = ScriptedLlm(_by_words(), port=int(sys.argv[1]))
    server.log = sys.argv[2]
    with server:
        threading.Event().wait()
