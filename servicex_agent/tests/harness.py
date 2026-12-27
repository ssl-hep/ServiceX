"""Runs a turn as in production: the app and the orchestrator with Temporal's default data
converter (`env.client`), the agent with a client of its own from `worker.connect`."""

import asyncio
import base64
import contextlib
import dataclasses
import os
import re
import signal
import subprocess
import sys
import uuid
from datetime import timedelta

from scripted_llm import KEY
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


def readable(history) -> str:
    """Temporal's history as text, with what its payloads hold, which JSON has as base64"""
    text = history.to_json()
    payloads = re.findall(r'"data": "([^"]*)"', text)
    decoded = [base64.b64decode(p).decode(errors="replace") for p in payloads]
    assert any(REQUEST_ID in payload for payload in decoded)
    return "\n".join([text, *decoded])


async def start_turn(env, turn=1):
    """For a worker that runs already. Returns the status and Temporal's history."""
    id = f"diagnosis-{uuid.uuid4()}"
    result = await env.client.execute_workflow(
        "AgentTurnWorkflow",
        dataclasses.asdict(AgentTurnInput(REQUEST_ID, turn, 1, ORCHESTRATOR_QUEUE)),
        id=id,
        task_queue=TASK_QUEUE,
    )
    history = await env.client.get_workflow_handle(id).fetch_history()
    return result["status"], readable(history)


def with_llm(llm, **settings):
    return {
        "LLM_BASE_URL": llm.url,
        "LLM_MODEL": "scripted",
        "LLM_API_KEY": f"{KEY}\n",
        **settings,
    }
