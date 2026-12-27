# First: it sets what the libraries below read while they are imported
from servicex_agent.privacy import configure_logging  # isort: skip

import asyncio
import logging
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Worker

from servicex_agent.config import Settings, SettingsError
from servicex_agent.contract import TASK_QUEUE
from servicex_agent.llm import build_plugin
from servicex_agent.prompt import Preparation
from servicex_agent.stub import StubAgent
from servicex_agent.tracing import Tracing, start_tracing
from servicex_agent.workflow import AgentTurnWorkflow

logger = logging.getLogger(__name__)

MAX_CONNECT_BACKOFF_SECONDS = 30.0
# Together a little less than the pod's grace period of 30 seconds
GRACEFUL_SHUTDOWN = timedelta(seconds=20)
FLUSH_MS = 5000


async def connect(settings: Settings) -> Client:
    """Connect to Temporal, waiting until it and our namespace exist.

    On a fresh install both come up after this pod does (see the orchestrator's
    `worker.connect`).
    """
    plugin = build_plugin(settings)
    backoff = 1.0
    while True:
        try:
            client = await Client.connect(
                settings.temporal_address,
                namespace=settings.temporal_namespace,
                plugins=[plugin],
            )
            await client.workflow_service.describe_namespace(
                DescribeNamespaceRequest(namespace=settings.temporal_namespace)
            )
            return client
        except RuntimeError as err:
            # What Client.connect raises when the frontend is unreachable
            reason = err
        except RPCError as err:
            if err.status not in (RPCStatusCode.NOT_FOUND, RPCStatusCode.UNAVAILABLE):
                raise
            reason = err
        logger.warning(
            "Temporal at %s, namespace %r, is not ready yet: %s",
            settings.temporal_address,
            settings.temporal_namespace,
            reason,
        )
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, MAX_CONNECT_BACKOFF_SECONDS)


def build_worker(client: Client, settings: Settings) -> Worker:
    return Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[AgentTurnWorkflow],
        activities=[
            Preparation(settings).prepare_turn,
            StubAgent(settings).answer,
            Tracing().record_trace,
        ],
        activity_executor=ThreadPoolExecutor(8),
        graceful_shutdown_timeout=GRACEFUL_SHUTDOWN,
    )


async def run(settings: Settings) -> None:
    tracer_provider = start_tracing(settings)
    try:
        await serve(settings)
    finally:
        if tracer_provider is not None:
            await asyncio.to_thread(tracer_provider.force_flush, FLUSH_MS)


async def serve(settings: Settings) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    # A pod that is stopped while it still waits for Temporal exits at once.
    connecting = asyncio.create_task(connect(settings))
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait({connecting, stopping}, return_when=asyncio.FIRST_COMPLETED)
    if not connecting.done():
        connecting.cancel()
        return
    client = connecting.result()

    async with build_worker(client, settings):
        logger.info("Polling %r at %s", TASK_QUEUE, settings.temporal_address)
        if settings.stub:
            logger.warning(
                "Answers are canned: AGENT_STUB is on, no language model is used"
            )
        else:
            logger.info(
                "Asking %s at %s, sending the %s facts",
                settings.llm_model,
                settings.llm_base_url,
                settings.llm_send,
            )
            logger.info(
                "Prompt and traces: %s", settings.mlflow_tracking_uri or "no MLflow"
            )
            for server in settings.mcp_servers:
                logger.info(
                    "Looking things up with %s at %s: %s",
                    server.name,
                    server.host,
                    ", ".join(server.allowed_tools),
                )
            if not settings.mcp_servers:
                logger.info("No MCP servers, so nothing can be looked up")
        await stopping
        logger.info("Shutdown requested, finishing the open turns")


def main() -> None:
    try:
        settings = Settings.from_env()
    except SettingsError as err:
        sys.exit(f"servicex-agent can't start: {err}")
    configure_logging(settings.log_level)
    workflow.logger.workflow_info_on_message = False
    activity.logger.activity_info_on_message = False
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
