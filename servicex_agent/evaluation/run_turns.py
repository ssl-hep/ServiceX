"""Runs chats through the real worker and workflow, without the rest of ServiceX.

What the app and the orchestrator do is only imitated here, in memory, so nothing is saved.
Import this before `mlflow`: it sets what the libraries may log and send.
"""

import asyncio
import contextlib
import os
import pathlib
import sys
import time
from dataclasses import asdict, dataclass, replace
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "src"))

from servicex_agent import privacy  # noqa: E402,F401  isort:skip  before openai

os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"  # an advertisement on every start

from temporalio import activity  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from servicex_agent.config import Settings  # noqa: E402
from servicex_agent.contract import (  # noqa: E402
    TASK_QUEUE,
    TURN_READY,
    AgentTurnInput,
    HistoryMessage,
    TurnContext,
    TurnReply,
)
from servicex_agent.question import split_options  # noqa: E402
from servicex_agent.tracing import start_tracing  # noqa: E402
from servicex_agent.worker import build_worker, connect  # noqa: E402

QUEUE = "evaluation-orchestrator"


def snapshot(inputs: dict[str, Any]) -> dict[str, Any]:
    """What the app saves of a failed request"""
    name = inputs["name"]
    return {
        "error": inputs.get("error") or f"{split_options(name)[0]} not found",
        "did": f"rucio://{name}",
        "title": inputs.get("title"),
        "selection": inputs.get("selection"),
        "logs": [
            {"level": "INFO", "component": "rucio_did_finder", "message": line}
            for line in inputs.get("logs") or []
        ],
    }


@dataclass
class Turn:
    message: str | None  # None for the diagnosis itself
    reply: dict[str, Any]  # a TurnReply
    seconds: float


class Chats:
    """Keeps the chats in memory, by request id."""

    def __init__(self, client):
        self._client = client
        self._contexts: dict[str, TurnContext] = {}
        self._replies: dict[str, TurnReply] = {}

    @activity.defn
    async def read_turn_context(self, input: AgentTurnInput) -> TurnContext:
        return self._contexts[input.request_id]

    @activity.defn
    async def record_reply(self, reply: TurnReply) -> bool:
        self._replies[reply.request_id] = reply
        return True

    async def run(
        self,
        id: str,
        inputs: dict[str, Any],
        messages: list[str],
        prompt_version: str | None = None,
    ) -> list[Turn]:
        """The diagnosis and the follow-ups. Stops at a turn that fails. `prompt_version`
        pins the chat to that prompt from the start."""
        context = TurnContext(
            "does_not_exist", snapshot(inputs), prompt_version=prompt_version
        )
        self._contexts[id] = context
        turns = []
        for number, message in enumerate([None, *messages]):
            context.message = message
            began = time.monotonic()
            await self._client.execute_workflow(
                "AgentTurnWorkflow",
                AgentTurnInput(id, number, 1, QUEUE),
                id=f"diagnosis-{id}-turn-{number}",
                task_queue=TASK_QUEUE,
            )
            reply = self._replies[id]
            turns.append(Turn(message, asdict(reply), time.monotonic() - began))
            if reply.status != TURN_READY:
                break
            if message is not None:
                context.history.append(HistoryMessage(number, "user", message))
            context.history.append(
                HistoryMessage(number, "assistant", reply.content, reply.items)
            )
            context.prompt_version = context.prompt_version or reply.prompt_version
        return turns


@contextlib.asynccontextmanager
async def agent(settings: Settings):
    """The worker, on a local Temporal dev server. Yields the Chats to run."""
    async with await WorkflowEnvironment.start_local(
        dev_server_log_level="error"
    ) as env:
        address = env.client.service_client.config.target_host
        settings = replace(settings, temporal_address=address)
        tracer_provider = start_tracing(settings)
        chats = Chats(env.client)
        async with (
            Worker(
                env.client,
                task_queue=QUEUE,
                activities=[chats.read_turn_context, chats.record_reply],
            ),
            build_worker(await connect(settings), settings),
        ):
            yield chats
        if tracer_provider is not None:
            await asyncio.to_thread(tracer_provider.force_flush)
