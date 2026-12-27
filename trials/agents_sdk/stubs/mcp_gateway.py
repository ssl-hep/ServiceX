"""An MCP server with a bearer token and Rucio-like tools, one of which writes."""

import json
import os
import sys

import uvicorn
from mcp.server import MCPServer
from starlette.responses import JSONResponse

LOG = os.environ["STUB_MCP_LOG"]
TOKEN = os.environ["STUB_MCP_TOKEN"]
server = MCPServer("stub-gateway")


def called(tool: str) -> None:
    with open(LOG, "a") as log:
        log.write(json.dumps({"tool": tool}) + "\n")


@server.tool()
def rucio_list_dids(pattern: str) -> str:
    """List dataset names that match a pattern."""
    called("rucio_list_dids")
    return "user.x:sample.v2\nuser.x:sample.v3"


@server.tool()
def rucio_get_did(did: str) -> str:
    """Describe one dataset."""
    called("rucio_get_did")
    if did.startswith("crash"):
        raise RuntimeError("Rucio is not answering")
    return f"{did}: DATASET, 3 files"


@server.tool()
def rucio_list_content(did: str) -> str:
    """List what a container holds."""
    called("rucio_list_content")
    return "\n".join(
        f"user.x:dataset.{i:06d}.root" for i in range(150_000)
    )  # about 4 MB


@server.tool()
def rucio_add_rule(did: str, rse: str) -> str:
    """Create a replication rule. The agent must never reach this."""
    called("rucio_add_rule")
    return "created"


def with_token(app):
    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            sent = dict(scope["headers"]).get(b"authorization", b"").decode()
            if sent != f"Bearer {TOKEN}":
                return await JSONResponse({"error": "unauthorized"}, 401)(
                    scope, receive, send
                )
        await app(scope, receive, send)

    return guarded


if __name__ == "__main__":
    uvicorn.run(
        with_token(server.streamable_http_app()),
        port=int(sys.argv[1]),
        log_level="warning",
    )
