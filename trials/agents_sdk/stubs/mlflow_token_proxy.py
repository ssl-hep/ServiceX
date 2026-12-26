"""Stands in for whatever checks the service account's token in front of MLflow."""

import base64
import os
import sys

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

BACKEND = os.environ["STUB_MLFLOW_BACKEND"]
USER, TOKEN = (os.environ[f"MLFLOW_TRACKING_{x}"] for x in ("USERNAME", "PASSWORD"))
SIGN_IN = "Basic " + base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()
client = httpx2.AsyncClient(timeout=30)


async def forward(request: Request) -> Response:
    # Like mlflow-oidc-auth: a token it issued is a password, not a bearer token.
    if request.headers.get("authorization") != SIGN_IN:
        return Response('{"detail":"Authentication required"}', 401)
    skip = {"host", "authorization", "content-length"}
    answer = await client.request(
        request.method,
        f"{BACKEND}{request.url.path}",
        params=request.url.query,
        content=await request.body(),
        headers={k: v for k, v in request.headers.items() if k not in skip},
    )
    return Response(
        answer.content,
        answer.status_code,
        media_type=answer.headers.get("content-type"),
    )


if __name__ == "__main__":
    methods = ["GET", "POST", "PATCH", "PUT", "DELETE"]
    app = Starlette(routes=[Route("/{path:path}", forward, methods=methods)])
    uvicorn.run(app, port=int(sys.argv[1]), log_level="warning")
