"""A turn with a (scripted) language model: what it is asked, what comes back, how a turn
fails and what stops it."""

import dataclasses
import http.server
import threading

import pytest
from harness import REQUEST_ID, SNAPSHOT, FakeOrchestrator, run_turn, settings_for
from scripted_llm import KEY, Raw, ScriptedLlm, Status, Text, ToolCall

from servicex_agent import failures, llm
from servicex_agent.config import TurnLimits
from servicex_agent.contract import (
    TURN_FAILED,
    TURN_READY,
    HistoryMessage,
    TurnContext,
)
from servicex_agent.limits import MAX_OUTPUT_TOKENS
from servicex_agent.prompt import BUILT_IN, BUILT_IN_VERSION, NO_TOOLS_TAIL
from servicex_agent.workflow import WRAP_UP


async def ask(env, llm, context=None, turn=0, workflow_id=None, **settings):
    """One turn. Returns its reply."""
    settings = {"llm_model": "scripted", "llm_api_key": KEY, **settings}
    limits = settings.pop("limits", TurnLimits())
    made = settings_for(env, llm_base_url=getattr(llm, "url", llm), **settings)
    # Tests use lower limits than the settings allow.
    made = dataclasses.replace(made, limits=limits)
    orchestrator = FakeOrchestrator(context)
    result = await run_turn(env, orchestrator, made, turn, workflow_id=workflow_id)
    [reply] = orchestrator.replies
    assert result == {"status": reply.status}
    return reply


def message(kind, limits=TurnLimits()):
    return failures.user_message(
        kind,
        request_id=REQUEST_ID,
        calls=limits.llm_calls,
        tokens=limits.tokens,
        seconds=limits.seconds,
    )


async def test_an_answer(env):
    with ScriptedLlm("The scope looks wrong.") as llm:
        reply = await ask(env, llm)
    assert (reply.status, reply.content) == (TURN_READY, "The scope looks wrong.")
    assert reply.items == [{"role": "assistant", "content": "The scope looks wrong."}]
    assert reply.tools == [] and reply.prompt_version == BUILT_IN_VERSION
    assert len(reply.prompt_version) <= 64  # the column's size

    [request] = llm.requests
    assert llm.keys == [f"Bearer {KEY}"]
    assert request["model"] == "scripted"
    assert request["max_tokens"] == MAX_OUTPUT_TOKENS
    assert not request.get("tools") and not request.get("stream")
    system, question = request["messages"]
    assert system["role"] == "system"
    assert system["content"] == f"{BUILT_IN}\n\n{NO_TOOLS_TAIL}"
    assert question["role"] == "user" and "mc23:foo not found" in question["content"]


async def test_a_follow_up_gets_the_question_again_and_each_turn_once(env):
    context = TurnContext(
        "does_not_exist",
        SNAPSHOT,
        message="And now?",
        history=[
            HistoryMessage(
                0, "assistant", "First.", [{"role": "assistant", "content": "First."}]
            ),
            HistoryMessage(1, "user", "Why?"),
            HistoryMessage(1, "assistant", "Second.", None),  # its items were dropped
            HistoryMessage(2, "user", "This turn failed."),
        ],
    )
    with ScriptedLlm("Third.") as llm:
        first = await ask(env, llm)
        reply = await ask(env, llm, context, turn=3)
    assert first.status == TURN_READY
    # Not to_input_list(), which would have all earlier turns in it as well
    assert reply.items == [{"role": "assistant", "content": "Third."}]
    asked = llm.requests[0]["messages"]
    assert llm.messages[:2] == asked
    assert [(m["role"], m["content"]) for m in llm.messages[2:]] == [
        ("assistant", "First."),
        ("user", "Why?"),
        ("assistant", "Second."),
        ("user", "This turn failed.\n\nAnd now?"),
    ]


async def test_an_endpoint_without_a_key(env):
    with ScriptedLlm("Fine.") as llm:
        reply = await ask(env, llm, llm_api_key="")
    assert reply.status == TURN_READY and llm.keys == ["Bearer none"]


@pytest.mark.parametrize(
    "step, kind, calls",
    [
        (Status(401), failures.DENIED, 1),
        (Status(403), failures.DENIED, 1),
        (Status(429, "insufficient_quota"), failures.DENIED, 1),
        (Status(429), failures.BUSY, 3),
        (Status(429, headers={"retry-after": "1"}), failures.BUSY, 3),
        (Status(429, headers={"retry-after": "3600"}), failures.BUSY, 1),
        (Status(500), failures.UNAVAILABLE, 3),
        (Status(503, headers={"x-should-retry": "false"}), failures.UNAVAILABLE, 3),
        (Status(400, "context_length_exceeded"), failures.REFUSED, 1),
        (Status(404, "model_not_found"), failures.REFUSED, 1),
        (Raw("<html>Please log in</html>"), failures.UNAVAILABLE, 3),
        (Raw({"error": {"message": f"{KEY} mc23:foo"}}), failures.UNAVAILABLE, 3),
        (Text(""), failures.EMPTY, 3),
        (Text("", finish_reason="length"), failures.CUT, 1),
        (Text("Half an ans", finish_reason="length"), failures.CUT, 1),
        (Text("", refusal="I'd rather not"), failures.REFUSED, 1),
        (Text("", finish_reason="content_filter"), failures.REFUSED, 1),
    ],
    ids=lambda v: str(v)[:60],
)
async def test_failures(env, step, kind, calls):
    with ScriptedLlm(step) as llm:
        reply = await ask(env, llm)
    assert (reply.status, reply.content) == (TURN_FAILED, message(kind))
    assert (reply.items, reply.prompt_version) == (None, None)
    assert len(llm.requests) == calls


async def test_the_llm_is_down(env):
    with ScriptedLlm("Never asked") as llm:
        pass
    reply = await ask(env, llm)
    assert (reply.status, reply.content) == (
        TURN_FAILED,
        message(failures.UNAVAILABLE),
    )


async def test_a_call_that_hangs(env, monkeypatch):
    monkeypatch.setattr(llm, "CALL_SECONDS", 0.2)
    with ScriptedLlm(Text("Too late", seconds=1)) as scripted:
        reply = await ask(env, scripted)
    assert reply.content == message(failures.TIMEOUT)
    assert len(scripted.requests) == 3


@pytest.mark.parametrize("step", [Status(429), Status(500), Text("")])
async def test_a_second_try_helps(env, step):
    with ScriptedLlm(step, "An answer after all.") as llm:
        reply = await ask(env, llm)
    assert (reply.status, reply.content) == (TURN_READY, "An answer after all.")
    assert len(llm.requests) == 2


async def test_no_redirect_is_followed(env):
    """`openai` follows them by default, and would take the chat with it."""
    with ScriptedLlm("From elsewhere") as elsewhere:

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                self.send_response(307)
                self.send_header("location", f"{elsewhere.url}/chat/completions")
                self.send_header("content-length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        reply = await ask(env, f"http://127.0.0.1:{server.server_port}/v1")
        server.shutdown()
        server.server_close()
    assert reply.content == message(failures.REFUSED)
    assert elsewhere.requests == []


# The limits


async def test_the_turn_takes_too_long(env):
    limits = TurnLimits(seconds=1)
    with ScriptedLlm(Text("Too late", seconds=4)) as llm:
        reply = await ask(env, llm, limits=limits)
    assert (reply.status, reply.content) == (
        TURN_FAILED,
        message(failures.TIME_LIMIT, limits),
    )


async def test_failed_attempts_count_as_calls(env):
    with ScriptedLlm(Status(500)) as llm:
        reply = await ask(env, llm, limits=TurnLimits(llm_calls=3))
    assert reply.content == message(failures.UNAVAILABLE)
    assert len(llm.requests) == 2  # the third is kept for wrapping up


async def test_a_made_up_tool_is_no_lookup(env):
    steps = ToolCall("rucio_get_did", {"did": "mc23:foo"}), "Sorry, I only guess."
    with ScriptedLlm(*steps) as llm:
        reply = await ask(env, llm)
    assert (reply.status, reply.content) == (TURN_READY, "Sorry, I only guess.")
    assert reply.tools == []
    assert reply.items == [{"role": "assistant", "content": "Sorry, I only guess."}]
    assert [m["role"] for m in llm.messages[2:]] == ["assistant", "tool"]


async def test_a_model_that_only_calls_tools_is_told_to_answer(env):
    def step(body):
        if body["messages"][-1]["content"] == WRAP_UP:
            return "My best guess."
        return ToolCall("rucio_get_did", {"did": "mc23:foo"})

    with ScriptedLlm(step) as llm:
        reply = await ask(env, llm)
    assert (reply.status, reply.content) == (TURN_READY, "My best guess.")
    assert len(llm.requests) == 4


@pytest.mark.parametrize("calls", [2, 3])
async def test_the_limit_of_calls(env, calls):
    limits = TurnLimits(llm_calls=calls)
    with ScriptedLlm(ToolCall("rucio_get_did", {"did": "mc23:foo"})) as llm:
        reply = await ask(env, llm, limits=limits)
    assert (reply.status, reply.content) == (
        TURN_FAILED,
        message(failures.CALL_LIMIT, limits),
    )
    assert len(llm.requests) == calls
    assert llm.messages[-1]["content"] == WRAP_UP


@pytest.mark.parametrize(
    "step",
    [
        ToolCall("no_such_tool", {}, tokens=29_000),
        # Not every provider says what a call used
        ToolCall("no_such_tool", {"text": "x" * 90_000}, tokens=None),
    ],
    ids=["told", "estimated"],
)
async def test_the_limit_of_tokens(env, step):
    limits = TurnLimits(tokens=30_000)
    with ScriptedLlm(step) as llm:
        reply = await ask(env, llm, limits=limits)
    assert (reply.status, reply.content) == (
        TURN_FAILED,
        message(failures.TOKEN_LIMIT, limits),
    )
    assert len(llm.requests) == 1
