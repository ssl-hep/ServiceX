"""AgentTurnWorkflow with the stub agent, against an in-memory orchestrator.

The app and the orchestrator use `env.client`, with Temporal's default data converter. The
agent has a client of its own, from `worker.connect`, with the plugin's Pydantic one.
"""

import asyncio
import dataclasses
import uuid
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from servicex_agent.config import Settings
from servicex_agent.contract import (
    TASK_QUEUE,
    TURN_FAILED,
    TURN_GONE,
    TURN_READY,
    AgentTurnInput,
    HistoryMessage,
    TurnContext,
    TurnReply,
)
from servicex_agent.stub import SLOW_SECONDS, AnswerInput, StubAgent
from servicex_agent.worker import build_worker, connect
from servicex_agent.workflow import ANSWER_TIMEOUT, FAILED_REPLY, AgentTurnWorkflow

ORCHESTRATOR_QUEUE = "test-orchestrator"
SNAPSHOT = {"error": "mc23:foo not found", "did": "rucio://mc23:foo"}


class FakeOrchestrator:
    def __init__(self, context=None, gone=False, waits=True):
        self.context = context or TurnContext("does_not_exist", SNAPSHOT)
        self.gone = gone
        self.waits = waits
        self.replies: list[TurnReply] = []

    @activity.defn
    async def read_turn_context(self, input: AgentTurnInput) -> TurnContext:
        if self.gone:
            raise ApplicationError("gone", type=TURN_GONE, non_retryable=True)
        return self.context

    @activity.defn
    async def record_reply(self, reply: TurnReply) -> bool:
        self.replies.append(reply)
        return self.waits


@pytest.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


def settings_for(env, **settings):
    return Settings(
        **{
            "temporal_address": env.client.service_client.config.target_host,
            "temporal_namespace": env.client.namespace,
            "stub": True,
            "stub_delay_seconds": 0,
            **settings,
        }
    )


async def run_turn(env, orchestrator, turn=0, attempt=1, **settings):
    """Start a turn the way the app does: by name, with a plain dict."""
    settings = settings_for(env, **settings)
    async with (
        Worker(
            env.client,
            task_queue=ORCHESTRATOR_QUEUE,
            activities=[orchestrator.read_turn_context, orchestrator.record_reply],
        ),
        build_worker(await connect(settings), settings),
    ):
        return await env.client.execute_workflow(
            "AgentTurnWorkflow",
            dataclasses.asdict(AgentTurnInput("r", turn, attempt, ORCHESTRATOR_QUEUE)),
            id=f"diagnosis-{uuid.uuid4()}-turn-{turn}",
            task_queue=TASK_QUEUE,
            execution_timeout=timedelta(minutes=15),
        )


async def test_the_diagnosis_quotes_the_lookup_error(env):
    orchestrator = FakeOrchestrator()
    assert await run_turn(env, orchestrator) == {"status": TURN_READY}
    [reply] = orchestrator.replies
    assert (reply.request_id, reply.turn, reply.attempt) == ("r", 0, 1)
    assert reply.status == TURN_READY
    assert "mc23:foo not found" in reply.content
    assert reply.tools == [
        {"name": "stub_lookup", "input": "rucio://mc23:foo", "ok": True}
    ]
    assert reply.items and reply.prompt_version == "stub"


async def test_a_follow_up_sees_the_question_and_the_chat(env):
    context = TurnContext(
        "does_not_exist",
        SNAPSHOT,
        message="Are you sure?",
        history=[HistoryMessage(0, "assistant", "Try mc23.", [])],
    )
    orchestrator = FakeOrchestrator(context)
    await run_turn(env, orchestrator, turn=1)
    [reply] = orchestrator.replies
    assert "Are you sure?" in reply.content
    assert "1 earlier reply" in reply.content


async def test_a_failed_answer_is_recorded(env):
    orchestrator = FakeOrchestrator()
    result = await run_turn(env, orchestrator, stub_fail_attempts=1)
    assert result == {"status": TURN_FAILED}
    [reply] = orchestrator.replies
    assert (reply.status, reply.content) == (TURN_FAILED, FAILED_REPLY)
    assert (reply.tools, reply.items) == ([], None)


async def test_the_retry_of_a_failed_answer_works(env):
    orchestrator = FakeOrchestrator()
    result = await run_turn(env, orchestrator, attempt=2, stub_fail_attempts=1)
    assert result == {"status": TURN_READY}


@pytest.mark.parametrize("attempt, status", [(1, TURN_FAILED), (2, TURN_READY)])
async def test_a_message_can_make_the_stub_fail_once(env, attempt, status):
    context = TurnContext("does_not_exist", SNAPSHOT, message="please !fail")
    result = await run_turn(env, FakeOrchestrator(context), turn=1, attempt=attempt)
    assert result == {"status": status}


async def test_an_answer_that_never_comes_fails(env, monkeypatch):
    """The app gives a turn 15 minutes, so the answer gets less than that."""
    assert ANSWER_TIMEOUT <= timedelta(minutes=13)
    monkeypatch.setattr("servicex_agent.workflow.ANSWER_TIMEOUT", timedelta(seconds=1))
    orchestrator = FakeOrchestrator()
    async with (
        Worker(
            env.client,
            task_queue=ORCHESTRATOR_QUEUE,
            activities=[orchestrator.read_turn_context, orchestrator.record_reply],
        ),
        # No worker serves the agent's activity. Unsandboxed, to see the shorter timeout.
        Worker(
            await connect(settings_for(env)),
            task_queue=TASK_QUEUE,
            workflows=[AgentTurnWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result = await env.client.execute_workflow(
            AgentTurnWorkflow.run,
            AgentTurnInput("r", 0, 1, ORCHESTRATOR_QUEUE),
            id=f"diagnosis-{uuid.uuid4()}-turn-0",
            task_queue=TASK_QUEUE,
        )
    assert result.status == TURN_FAILED
    assert orchestrator.replies[0].content == FAILED_REPLY


async def test_a_turn_nobody_waits_for_does_nothing(env):
    orchestrator = FakeOrchestrator(gone=True)
    assert await run_turn(env, orchestrator) == {"status": TURN_GONE}
    assert orchestrator.replies == []


async def test_a_reply_nobody_waits_for_is_no_error(env):
    assert await run_turn(env, FakeOrchestrator(waits=False)) == {"status": TURN_GONE}


async def test_a_slow_message(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    context = TurnContext("does_not_exist", {}, message="!slow")
    agent = StubAgent(Settings(stub_delay_seconds=1))
    answer = await ActivityEnvironment().run(agent.answer, AnswerInput(context, 1))
    assert slept == [1 + SLOW_SECONDS]
    assert "!slow" in answer.content
