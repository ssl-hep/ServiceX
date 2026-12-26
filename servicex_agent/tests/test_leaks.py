"""The worker as its own process, at LOG_LEVEL=DEBUG, with planted text and keys. Then a
search for them in its log, in Temporal's history and in what the LLM got, and a list of
the hosts it talked to."""

import asyncio
import contextlib
import dataclasses
import os
import signal
import subprocess
import sys
import uuid

import httpx2
import pytest
from harness import (
    ORCHESTRATOR_QUEUE,
    REQUEST_ID,
    FakeOrchestrator,
    orchestrator_worker,
)
from scripted_llm import KEY, Raw, ScriptedLlm, Status, Text

from servicex_agent.contract import (
    TASK_QUEUE,
    TURN_FAILED,
    TURN_READY,
    AgentTurnInput,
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

# Writes down every host that the process looks up or connects to
WORKER = """
import sys
out = open(sys.argv[1], "a", buffering=1)
def hook(event, args):
    if event == "socket.getaddrinfo":
        host = args[0]
        print(host.decode() if isinstance(host, bytes) else host, file=out)
    elif event == "socket.connect" and isinstance(args[1], tuple):
        print(args[1][0], file=out)
sys.addaudithook(hook)
from servicex_agent.worker import main
main()
"""


@contextlib.asynccontextmanager
async def agent_process(env, tmp_path, **settings):
    """Yields the paths of its log and of the hosts it contacted."""
    log, hosts = tmp_path / "log", tmp_path / "hosts"
    hosts.touch()
    with log.open("w") as out:
        process = subprocess.Popen(
            [sys.executable, "-c", WORKER, str(hosts)],
            env={
                **os.environ,
                "PYTHONPATH": "src",
                "TEMPORAL_ADDRESS": env.client.service_client.config.target_host,
                "TEMPORAL_NAMESPACE": env.client.namespace,
                "LOG_LEVEL": "DEBUG",
                # What a debugging admin could have left behind
                "OPENAI_LOG": "debug",
                "OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "0",
                # With this, the Agents SDK would upload its traces to OpenAI
                "OPENAI_API_KEY": KEY,
                **settings,
            },
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        yield log, hosts
    finally:
        process.send_signal(signal.SIGTERM)
        code = await asyncio.to_thread(process.wait, 30)
    assert code == 0, log.read_text()


async def turn(env, orchestrator):
    id = f"diagnosis-{uuid.uuid4()}"
    result = await env.client.execute_workflow(
        "AgentTurnWorkflow",
        dataclasses.asdict(AgentTurnInput(REQUEST_ID, 1, 1, ORCHESTRATOR_QUEUE)),
        id=id,
        task_queue=TASK_QUEUE,
    )
    history = await env.client.get_workflow_handle(id).fetch_history()
    return result["status"], history.to_json()


def with_llm(llm, **settings):
    return {
        "LLM_BASE_URL": llm.url,
        "LLM_MODEL": "scripted",
        "LLM_API_KEY": f"{KEY}\n",
        **settings,
    }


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
            turns = [await turn(env, orchestrator) for _ in steps]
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
            assert (await turn(env, orchestrator))[0] == TURN_READY
    for planted in HELD_BACK:
        assert planted in str(llm.requests) and planted not in log.read_text()


async def test_the_stub_contacts_nobody(env, tmp_path):
    orchestrator = FakeOrchestrator(CONTEXT)
    stub = {"AGENT_STUB": "true", "AGENT_STUB_DELAY_SECONDS": "0"}
    async with (
        orchestrator_worker(env, orchestrator),
        agent_process(env, tmp_path, **stub) as (log, hosts),
    ):
        assert (await turn(env, orchestrator))[0] == TURN_READY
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
