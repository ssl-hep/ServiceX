"""A Chat Completions endpoint that follows a script, chosen by a word in the user's message."""

import asyncio
import json
import os
import re
import sys
import uuid

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

LOG = os.environ["STUB_LLM_LOG"]
TOKEN = os.environ["LLM_API_KEY"]


def decide(messages: list[dict], tools: list[str]) -> tuple[str, dict] | str:
    """The next tool call, or the answer."""
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    asked = str(messages[last_user]["content"])
    results = [m for m in messages[last_user:] if m["role"] == "tool"]
    if "forbidden" in asked and not results:
        return "rucio_add_rule", {"did": "x:y", "rse": "SITE"}
    if not tools:
        return "Answer without tools."
    if "loop" in asked:
        return "rucio_list_dids", {"pattern": f"user.x:try{len(results)}*"}
    if "big" in asked and not results:
        return "rucio_list_content", {"did": "user.x:container"}
    if "toolfail" in asked and not results:
        return "rucio_get_did", {"did": "crash:me"}
    if "followup" in asked:
        return f"I remember {sum(m['role'] == 'tool' for m in messages)} tool results."
    if len(results) < (2 if "slow" in asked else 1):
        return "rucio_list_dids", {"pattern": "user.x:sample*"}
    return f"The tool said: {str(results[-1]['content'])[:200]}"


def diagnose(model: str, messages: list[dict], tools: list[str]) -> tuple | str:
    """For check_evaluation.py: stub-good does what the prompt says, stub-bad doesn't."""
    asked = next(m["content"] for m in messages if m["role"] == "user")
    name = re.search(r"^Dataset: (\S+)$", asked, re.M)[1]
    results = [str(m["content"]) for m in messages if m["role"] == "tool"]
    pattern = name.rsplit("_", 1)[0] + "*"
    if model == "stub-bad":
        if not results:
            return "rucio_list_dids", {"pattern": pattern}
        return f"`{name}` does not exist. Use:\n\n```\n{name}_tid01_00\n```"
    if not results:
        return "rucio_get_did", {"did": name}
    if "**name:**" in results[0]:
        return f"`{name}` exists in Rucio. Submit the request once more."
    if len(results) == 1:
        return "rucio_list_dids", {"pattern": pattern}
    if not (found := re.search(r"`(\S+?)`", results[1])):
        return f"`{name}` does not exist, and nothing similar fits."
    if len(results) == 2:
        return "rucio_get_did", {"did": found[1]}
    return f"Only the p tag is wrong. Use:\n\n```\n{found[1]}\n```"


async def completions(request: Request) -> JSONResponse:
    body = await request.json()
    tools = [t["function"]["name"] for t in body.get("tools") or []]
    authorized = request.headers.get("authorization") == f"Bearer {TOKEN}"
    with open(LOG, "a") as log:
        log.write(
            json.dumps({"tools": tools, "authorized": authorized, "body": body}) + "\n"
        )
    if not authorized:
        return JSONResponse({"error": {"message": "bad key"}}, 401)
    if "slow" in json.dumps(body["messages"]):
        await asyncio.sleep(2)
    if body["model"].startswith("stub-"):
        if body["model"] == "stub-bad" and "outage" in json.dumps(body["messages"]):
            return JSONResponse({"error": {"message": "scripted failure"}}, 400)
        step = diagnose(body["model"], body["messages"], tools)
    else:
        step = decide(body["messages"], tools)
    if isinstance(step, str):
        message, reason = {"role": "assistant", "content": step}, "stop"
    else:
        name, arguments = step
        call = {
            "id": f"call_{uuid.uuid4().hex[:8]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        message, reason = (
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [call],
            },
            "tool_calls",
        )
    return JSONResponse(
        {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )


if __name__ == "__main__":
    app = Starlette(
        routes=[Route("/v1/chat/completions", completions, methods=["POST"])]
    )
    uvicorn.run(app, port=int(sys.argv[1]), log_level="warning")
