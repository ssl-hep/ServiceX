"""The prompt from MLflow and the traces to it. The worker runs as its own process, since
tracing is set up once per process."""

import time

import pytest
from harness import (
    REQUEST_ID,
    FakeOrchestrator,
    agent_process,
    orchestrator_worker,
    start_turn,
    with_llm,
)
from fake_mlflow import FakeMlflow
from scripted_llm import KEY, ScriptedLlm, Status

from servicex_agent.contract import TURN_FAILED, TURN_READY, TurnContext
from servicex_agent.prompt import (
    BUILT_IN,
    BUILT_IN_VERSION,
    BUILT_IN_WITH_TOOLS,
    BUILT_IN_WITH_TOOLS_VERSION,
    NO_TOOLS_TAIL,
)

NAME = "servicex-diagnosis-no-tools"
PASSWORD = "planted-mlflow-password"
PROMPTS = {
    # What the trial registered. It orders lookups, so it must not be used here.
    "servicex-diagnosis": ["Call rucio_get_did first."],
    NAME: ["First version.", "Second version."],
}
ALIASES = {"servicex-diagnosis": {"production": 1}, NAME: {"production": 2}}
SNAPSHOT = {
    "error": "PLANTED-ERROR not found",
    "did": "rucio://mc23:foo",
    "title": "PLANTED-TITLE",
    "selection": "PLANTED-SELECTION",
    "logs": [{"message": "PLANTED-LOG"}],
}
HELD_BACK = ["PLANTED-TITLE", "PLANTED-SELECTION", "PLANTED-LOG"]


def orchestrator_with_logs(**kwargs):
    return FakeOrchestrator(TurnContext("does_not_exist", SNAPSHOT), **kwargs)


def with_mlflow(llm, mlflow, **settings):
    return with_llm(
        llm,
        MLFLOW_TRACKING_URI=getattr(mlflow, "url", mlflow),
        MLFLOW_TRACKING_USERNAME="agent",
        MLFLOW_TRACKING_PASSWORD=PASSWORD,
        AGENT_VERSION="1.2.3",
        **settings,
    )


def instructions(llm) -> str:
    text = llm.messages[0]["content"]
    assert text.endswith(NO_TOOLS_TAIL)
    return text.removesuffix(NO_TOOLS_TAIL).strip()


async def test_the_prompt_and_the_trace(env, tmp_path):
    orchestrator = orchestrator_with_logs()
    with (
        FakeMlflow(PROMPTS, ALIASES) as mlflow,
        ScriptedLlm(Status(500), "PLANTED-ANSWER", Status(401)) as llm,
    ):
        async with (
            orchestrator_worker(env, orchestrator),
            agent_process(env, tmp_path, **with_mlflow(llm, mlflow)) as (log, hosts),
        ):
            first, history = await start_turn(env, turn=0)
            asked = instructions(llm)
            second, _ = await start_turn(env, turn=1)
    assert (first, second) == (TURN_READY, TURN_FAILED)
    assert asked == "Second version."
    good, bad = orchestrator.replies
    assert good.prompt_version == f"{NAME}/2" and bad.prompt_version is None

    # One trace per turn, a failed one too
    assert mlflow.trace_ids == {good.trace_id, bad.trace_id}
    tags = mlflow.tags[good.trace_id]
    assert "mlflow.linkedPrompts" in tags
    assert {k: v for k, v in tags.items() if k.startswith("servicex.")} == {
        "servicex.request_id": REQUEST_ID,
        "servicex.turn": "0",
        "servicex.attempt": "1",
        "servicex.status": "ready",
        "servicex.prompt_version": f"{NAME}/2",
        "servicex.model": "scripted",
        "servicex.send": "minimal",
        "servicex.agent_version": "1.2.3",
    }
    assert mlflow.tags[bad.trace_id]["servicex.status"] == "failed"
    [root] = [
        s
        for s in mlflow.spans
        if not s.parent_span_id and f"tr-{s.trace_id.hex()}" == good.trace_id
    ]
    shown = {a.key: a.value.string_value for a in root.attributes}
    assert "PLANTED-ERROR" in shown["input.value"]
    assert shown["output.value"] == "PLANTED-ANSWER"

    traces = str(mlflow.exports)
    for planted in [*HELD_BACK, KEY, PASSWORD, "was refused for"]:
        assert planted not in traces, planted
    for planted in [KEY, PASSWORD, "was refused for"]:
        assert planted not in history, planted
    text = log.read_text()
    for planted in [*HELD_BACK, KEY, PASSWORD, "PLANTED-ERROR", "PLANTED-ANSWER"]:
        assert planted not in text, planted
    assert all(login.startswith("Basic ") for login in mlflow.logins)
    assert set(hosts.read_text().split()) == {"127.0.0.1"}


@pytest.mark.parametrize(
    "pinned, gets, version",
    [
        # The alias is on 2 by now, and the chat keeps its version.
        (f"{NAME}/1", "First version.", f"{NAME}/1"),
        ("built-in-0123456789ab", BUILT_IN, BUILT_IN_VERSION),
        # From before the settings changed
        ("servicex-diagnosis/1", "Second version.", f"{NAME}/2"),
        ("stub", "Second version.", f"{NAME}/2"),
        # Gone from MLflow
        (f"{NAME}/9", BUILT_IN, BUILT_IN_VERSION),
    ],
)
def test_a_chat_keeps_its_prompt(pinned, gets, version, monkeypatch):
    import mlflow as client

    from servicex_agent.config import Settings
    from servicex_agent.prompt import Preparation

    with FakeMlflow(PROMPTS, ALIASES) as mlflow:
        monkeypatch.setenv("MLFLOW_TRACKING_URI", mlflow.url)
        client.set_tracking_uri(mlflow.url)
        settings = Settings(llm_model="m", mlflow_tracking_uri=mlflow.url)
        setup = Preparation(settings).prepare_turn(pinned)
        client.set_tracking_uri(None)
    assert (setup.prompt, setup.prompt_version) == (gets, version)
    assert not any("name=servicex-diagnosis&" in r for r in mlflow.requests)


TOOLS = "servicex-diagnosis"
IN_IMAGE = (BUILT_IN, BUILT_IN_VERSION)
IN_IMAGE_WITH_TOOLS = (BUILT_IN_WITH_TOOLS, BUILT_IN_WITH_TOOLS_VERSION)
FROM_ALIAS = ("Second version.", f"{NAME}/2")
FROM_ALIAS_WITH_TOOLS = ("Call rucio_get_did first.", f"{TOOLS}/1")


@pytest.mark.parametrize(
    "pinned, without, with_tools",
    [
        (None, FROM_ALIAS, FROM_ALIAS_WITH_TOOLS),
        # A pin holds for the prompt it names. The other one follows its alias.
        (f"{NAME}/1", ("First version.", f"{NAME}/1"), FROM_ALIAS_WITH_TOOLS),
        (f"{TOOLS}/1", FROM_ALIAS, FROM_ALIAS_WITH_TOOLS),
        (BUILT_IN_VERSION, IN_IMAGE, FROM_ALIAS_WITH_TOOLS),
        (BUILT_IN_WITH_TOOLS_VERSION, FROM_ALIAS, IN_IMAGE_WITH_TOOLS),
        # From an older image, so nobody can tell which it was
        ("built-in-0123456789ab", IN_IMAGE, IN_IMAGE_WITH_TOOLS),
    ],
)
def test_two_prompts_with_a_gateway(pinned, without, with_tools, monkeypatch):
    import mlflow as client

    from servicex_agent.config import McpServer, Settings
    from servicex_agent.prompt import Preparation

    server = McpServer("facility", "http://127.0.0.1/mcp", ("rucio_get_did",), KEY)
    with FakeMlflow(PROMPTS, ALIASES) as mlflow:
        monkeypatch.setenv("MLFLOW_TRACKING_URI", mlflow.url)
        client.set_tracking_uri(mlflow.url)
        settings = Settings(
            llm_model="m", mlflow_tracking_uri=mlflow.url, mcp_servers=(server,)
        )
        setup = Preparation(settings).prepare_turn(pinned)
        client.set_tracking_uri(None)
    assert (setup.prompt, setup.prompt_version) == without
    assert (setup.tools_prompt, setup.tools_prompt_version) == with_tools
    # This goes into Temporal's history.
    assert setup.servers == ["facility"]
    assert KEY not in str(setup) and "127.0.0.1" not in str(setup)


async def answered_without_mlflow(env, tmp_path, mlflow, log_says):
    orchestrator = orchestrator_with_logs()
    with ScriptedLlm("PLANTED-ANSWER") as llm:
        async with (
            orchestrator_worker(env, orchestrator),
            agent_process(env, tmp_path, **with_mlflow(llm, mlflow)) as (log, _),
        ):
            started = time.monotonic()
            status, _ = await start_turn(env, turn=0)
            seconds = time.monotonic() - started
    [reply] = orchestrator.replies
    assert (status, reply.content) == (TURN_READY, "PLANTED-ANSWER")
    assert reply.prompt_version == BUILT_IN_VERSION
    assert instructions(llm) == BUILT_IN
    text = log.read_text()
    assert log_says in text and "PLANTED" not in text and PASSWORD not in text
    return seconds


async def test_mlflow_is_down(env, tmp_path):
    with FakeMlflow() as mlflow:
        pass
    await answered_without_mlflow(
        env, tmp_path, mlflow, "Using the prompt in the image"
    )


@pytest.mark.parametrize("status", [401, 500])
async def test_mlflow_is_broken(env, tmp_path, status):
    with FakeMlflow(PROMPTS, ALIASES, status=status) as mlflow:
        await answered_without_mlflow(
            env, tmp_path, mlflow, "The trace of turn 0 has no tags"
        )


async def test_mlflow_has_no_such_prompt(env, tmp_path):
    """As on a site that only has the trial's"""
    prompts = {"servicex-diagnosis": PROMPTS["servicex-diagnosis"]}
    with FakeMlflow(prompts, ALIASES) as mlflow:
        await answered_without_mlflow(
            env, tmp_path, mlflow, "Using the prompt in the image"
        )
    [tags] = mlflow.tags.values()
    assert tags["servicex.prompt_version"] == BUILT_IN_VERSION
    assert mlflow.linked == []


async def test_traces_follow_no_redirect(env, tmp_path):
    with FakeMlflow(PROMPTS, ALIASES) as elsewhere, FakeMlflow() as mlflow:
        mlflow.redirect_traces_to = f"{elsewhere.url}/v1/traces"
        await answered_without_mlflow(
            env, tmp_path, mlflow, "The trace of turn 0 has no tags"
        )
    assert elsewhere.requests == []


@pytest.mark.parametrize("waits", [True, False])
async def test_the_trace_is_tagged_after_the_reply_is_saved(env, tmp_path, waits):
    orchestrator = orchestrator_with_logs(waits=waits)
    with FakeMlflow(PROMPTS, ALIASES) as mlflow, ScriptedLlm("Fine.") as llm:
        async with (
            orchestrator_worker(env, orchestrator),
            agent_process(env, tmp_path, **with_mlflow(llm, mlflow)),
        ):
            _, history = await start_turn(env, turn=0)
    assert (history.count('"record_trace"') > 0) is waits
    if waits:
        assert history.index('"record_reply"') < history.index('"record_trace"')
    else:
        assert mlflow.tags == {}  # nobody waited for this reply
