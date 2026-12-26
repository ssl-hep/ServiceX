"""Runs a turn as in production: the app and the orchestrator with Temporal's default data
converter (`env.client`), the agent with a client of its own from `worker.connect`."""

import dataclasses
import uuid
from datetime import timedelta

from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from servicex_agent.config import Settings
from servicex_agent.contract import (
    TASK_QUEUE,
    TURN_GONE,
    AgentTurnInput,
    TurnContext,
    TurnReply,
)
from servicex_agent.worker import build_worker, connect

ORCHESTRATOR_QUEUE = "test-orchestrator"
REQUEST_ID = "4a3c-request"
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


def orchestrator_worker(env, orchestrator):
    return Worker(
        env.client,
        task_queue=ORCHESTRATOR_QUEUE,
        activities=[orchestrator.read_turn_context, orchestrator.record_reply],
    )


def settings_for(env, **settings) -> Settings:
    settings = Settings(
        temporal_address=env.client.service_client.config.target_host,
        temporal_namespace=env.client.namespace,
        **settings,
    )
    settings.check()
    return settings


async def run_turn(env, orchestrator, settings, turn=0, attempt=1, workflow_id=None):
    """Start a turn the way the app does: by name, with a plain dict."""
    async with (
        orchestrator_worker(env, orchestrator),
        build_worker(await connect(settings), settings),
    ):
        return await env.client.execute_workflow(
            "AgentTurnWorkflow",
            dataclasses.asdict(
                AgentTurnInput(REQUEST_ID, turn, attempt, ORCHESTRATOR_QUEUE)
            ),
            id=workflow_id or f"diagnosis-{uuid.uuid4()}-turn-{turn}",
            task_queue=TASK_QUEUE,
            execution_timeout=timedelta(minutes=15),
        )
