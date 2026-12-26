"""The worker as its own process, at LOG_LEVEL=DEBUG, with planted text and keys. Then a
search for them in its log, in Temporal's history and in what the LLM got, and a list of
the hosts it talked to."""

import os
import subprocess
import sys

import httpx2
import pytest
from harness import (
    FakeOrchestrator,
    agent_process,
    orchestrator_worker,
    start_turn,
    with_llm,
)
from scripted_llm import KEY, Raw, ScriptedLlm, Status, Text

from servicex_agent.contract import (
    TURN_FAILED,
    TURN_READY,
    HistoryMessage,
    TurnContext,
)
from servicex_agent.llm import RedactingClient

# What only the submitter and the admins may read
CHAT = "PLANTED-CHAT"
ERROR = "PLANTED-ERROR"
ANSWER = "PLANTED-ANSWER"
# What `minimal` keeps from the LLM
HELD_BACK = ["PLANTED-TITLE", "PLANTED-SELECTION", "PLANTED-LOG"]

CONTEXT = TurnContext(
    "does_not_exist",
    {
        "error": f"{ERROR} not found",
        "did": "rucio://mc23:foo",
        "title": "PLANTED-TITLE",
        "selection": "PLANTED-SELECTION",
        "logs": [{"message": "PLANTED-LOG"}],
    },
    message=f"{CHAT} question",
    history=[HistoryMessage(0, "assistant", f"{CHAT} answer")],
)


async def test_nothing_leaks(env, tmp_path):
    steps = [
        f"{ANSWER} here.",
        Status(401),
        Status(400),
        Raw({"error": {"message": f"{KEY} {CHAT}"}}, status=404),
        Text(ANSWER, finish_reason="length"),
    ]
    orchestrator = FakeOrchestrator(CONTEXT)
    with ScriptedLlm(*steps) as llm:
        async with (
            orchestrator_worker(env, orchestrator),
            agent_process(env, tmp_path, **with_llm(llm)) as (log, hosts),
        ):
            turns = [await start_turn(env) for _ in steps]
    assert [status for status, _ in turns] == [TURN_READY] + 4 * [TURN_FAILED]
    assert orchestrator.replies[0].content == f"{ANSWER} here."
    assert llm.keys == [f"Bearer {KEY}"] * len(steps)

    # The chat has to be in Temporal's history, since that is how it travels. The key and
    # what the provider says about an error don't.
    for _, history in turns:
        assert "getaddrinfo" not in history
        assert KEY not in history and "was refused for" not in history
        assert "whatever_the_provider_says" not in history

    text = log.read_text()
    assert "LLM call failed: LlmDenied (HTTP 401)" in text
    assert "Turn 1 ended without an answer: LlmRefused" in text
    for planted in [KEY, CHAT, ERROR, ANSWER, *HELD_BACK, "was refused for"]:
        assert planted not in text, planted

    asked = str(llm.requests)
    assert CHAT in asked and ERROR in asked
    for planted in HELD_BACK:
        assert planted not in asked

    # Temporal's client is written in Rust, so the hook doesn't see it.
    assert set(hosts.read_text().split()) == {"127.0.0.1"}


async def test_full_sends_the_rest(env, tmp_path):
    orchestrator = FakeOrchestrator(CONTEXT)
    with ScriptedLlm("Fine.") as llm:
        async with (
            orchestrator_worker(env, orchestrator),
            agent_process(env, tmp_path, **with_llm(llm, AGENT_LLM_SEND="full")) as (
                log,
                _,
            ),
        ):
            assert (await start_turn(env))[0] == TURN_READY
    for planted in HELD_BACK:
        assert planted in str(llm.requests) and planted not in log.read_text()


async def test_the_stub_contacts_nobody(env, tmp_path):
    orchestrator = FakeOrchestrator(CONTEXT)
    stub = {"AGENT_STUB": "true", "AGENT_STUB_DELAY_SECONDS": "0"}
    async with (
        orchestrator_worker(env, orchestrator),
        agent_process(env, tmp_path, **stub) as (log, hosts),
    ):
        assert (await start_turn(env))[0] == TURN_READY
    assert hosts.read_text() == ""
    assert "Answers are canned" in log.read_text()
    assert CHAT not in log.read_text()


@pytest.mark.parametrize("env_, says", [({}, "Nothing to answer with")])
def test_it_does_not_start_without_a_way_to_answer(env_, says):
    done = subprocess.run(
        [sys.executable, "-m", "servicex_agent.worker"],
        env={"PATH": os.environ["PATH"], "PYTHONPATH": "src", **env_},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1 and says in done.stderr
    assert "Traceback" not in done.stderr


async def test_an_error_that_quotes_a_header():
    """A key with a line break in it, which h11 repeats in its error"""
    headers = {"authorization": f"Bearer {KEY}\n"}
    with ScriptedLlm("Never asked") as llm:
        async with httpx2.AsyncClient() as client:
            with pytest.raises(httpx2.LocalProtocolError, match=KEY):
                await client.post(llm.url, headers=headers, json={})
        async with RedactingClient() as client:
            with pytest.raises(httpx2.ConnectError) as err:
                await client.post(llm.url, headers=headers, json={})
    assert str(err.value) == "LocalProtocolError" and err.value.__cause__ is None
