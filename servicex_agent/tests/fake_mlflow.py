"""As much of an MLflow server as the agent uses, by what MLflow 3.17.2 was seen to send
and get."""

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

API = "/api/2.0/mlflow"


class FakeMlflow:
    def __init__(self, prompts=None, aliases=None, status=200, seconds=0.0):
        # {name: [text of version 1, ...]} and {name: {alias: version}}
        self.prompts = prompts or {}
        self.aliases = aliases or {}
        # Break everything, or only be slow
        self.status = status
        self.seconds = seconds
        self.redirect_traces_to = None
        self.requests: list[str] = []
        self.logins: set[str] = set()
        self.exports: list[ExportTraceServiceRequest] = []
        # What came in after the root span of a trace: {trace id: {tag: value}}
        self.tags: dict[str, dict[str, str]] = {}
        self.tagged_at: list[float] = []
        self.linked: list[dict] = []
        mlflow = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _any(self):
                mlflow._answer(self)

            do_GET = do_POST = do_PATCH = _any

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self) -> "FakeMlflow":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def spans(self) -> list:
        return [
            span
            for export in self.exports
            for resource in export.resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        ]

    @property
    def trace_ids(self) -> set[str]:
        return {f"tr-{span.trace_id.hex()}" for span in self.spans}

    def _version(self, name: str, version: int) -> dict:
        text = self.prompts[name][version - 1]
        return {
            "name": name,
            "version": str(version),
            "creation_timestamp": 1,
            "last_updated_timestamp": 1,
            "tags": [
                {"key": "mlflow.prompt.is_prompt", "value": "true"},
                {"key": "_mlflow_prompt_type", "value": "text"},
                {"key": "mlflow.prompt.text", "value": text},
            ],
        }

    def _reply(self, path: str, query: dict, body: bytes) -> tuple[int, Any]:
        name = query.get("name")
        try:
            if path == f"{API}/registered-models/get":
                self.prompts[name]
                tag = {"key": "mlflow.prompt.is_prompt", "value": "true"}
                return 200, {"registered_model": {"name": name, "tags": [tag]}}
            if path == f"{API}/registered-models/alias":
                version = self.aliases[name][query["alias"]]
                return 200, {"model_version": self._version(name, version)}
            if path == f"{API}/model-versions/get":
                version = self._version(name, int(query["version"]))
                return 200, {"model_version": version}
        except (IndexError, KeyError):
            return 404, {"error_code": "RESOURCE_DOES_NOT_EXIST", "message": "no"}
        if path == "/v1/traces":
            self.exports.append(ExportTraceServiceRequest.FromString(body))
            return 200, {}
        if path == f"{API}/traces/link-prompts":
            self.linked.append(json.loads(body))
            return 200, {}
        trace_id = next((p for p in path.split("/") if p.startswith("tr-")), "")
        if trace_id not in self.trace_ids:
            return 400, {"error_code": "INVALID_PARAMETER_VALUE", "message": "no"}
        if path.endswith("/tags"):
            tag = json.loads(body)
            self.tags.setdefault(trace_id, {})[tag["key"]] = tag["value"]
            self.tagged_at.append(time.monotonic())
            return 200, {}
        info = {
            "trace_id": trace_id,
            "trace_location": {
                "type": "MLFLOW_EXPERIMENT",
                "mlflow_experiment": {"experiment_id": "0"},
            },
            "request_time": "2026-12-01T00:00:00Z",
            "state": "OK",
            "tags": self.tags.get(trace_id, {}),
        }
        return 200, {"trace": {"trace_info": info}}

    def _answer(self, http: BaseHTTPRequestHandler) -> None:
        url = urlsplit(http.path)
        body = http.rfile.read(int(http.headers.get("content-length") or 0))
        if http.headers.get("content-encoding") == "gzip":
            body = gzip.decompress(body)
        self.requests.append(f"{http.command} {url.path}?{url.query}")
        self.logins.add(http.headers.get("authorization", ""))
        time.sleep(self.seconds)
        if url.path == "/v1/traces" and self.redirect_traces_to:
            status, reply = 307, {}
        elif self.status != 200:
            # With the request in it, as a web framework in debug mode would do
            status, reply = self.status, {"message": repr(body)}
        else:
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            status, reply = self._reply(url.path, query, body)
        content = json.dumps(reply).encode()
        try:
            http.send_response(status)
            if status == 307:
                http.send_header("location", self.redirect_traces_to)
            http.send_header("content-type", "application/json")
            http.send_header("content-length", str(len(content)))
            http.end_headers()
            http.wfile.write(content)
        except OSError:
            pass  # the agent gave up
