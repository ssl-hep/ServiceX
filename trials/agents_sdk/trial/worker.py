"""The agent worker. Run with `python -m trial.worker`."""

import asyncio
import logging
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

# MLflow's client otherwise retries for minutes, and the turn waits for its prompt.
os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "1")
os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "5")
# MLflow's client otherwise reports usage to mlflow-telemetry.io.
os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")

from agents import OpenAIProvider, set_trace_processors  # noqa: E402
from agents.mcp import MCPServerStreamableHttp  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from mcp.types import CallToolResult, TextContent  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402
from temporalio.client import Client  # noqa: E402
from temporalio.common import RetryPolicy  # noqa: E402
from temporalio.openai_agents import (  # noqa: E402
    ModelActivityParameters,
    OpenAIAgentsPlugin,
)  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from . import config  # noqa: E402
from .activities import prepare_turn, record_trace  # noqa: E402
from .contract import AGENT_QUEUE  # noqa: E402
from .workflow import AgentTurnWorkflow  # noqa: E402

log = logging.getLogger("trial.worker")


class CappedMCPServer(MCPServerStreamableHttp):
    """Cuts large results before they reach Temporal's history or the LLM."""

    def __init__(self, limit: int, **kwargs):
        super().__init__(**kwargs)
        self._limit = limit

    async def call_tool(self, tool_name, arguments, meta=None) -> CallToolResult:
        result = await super().call_tool(tool_name, arguments, meta)
        text = "\n".join(c.text for c in result.content if isinstance(c, TextContent))
        size = len(text)
        if size > self._limit:
            text = f"{text[: self._limit]}\n[cut: {self._limit} of {size} characters shown]"
        # Structured content repeats the text, uncut, so it is left out.
        return CallToolResult(
            content=[TextContent(type="text", text=text)], is_error=result.is_error
        )


def mcp_factory(server: config.McpServer, limit: int):
    def create() -> MCPServerStreamableHttp:
        headers = {"Authorization": f"Bearer {server.token}"} if server.token else {}
        return CappedMCPServer(
            limit,
            name=server.name,
            params={"url": server.url, "headers": headers, "timeout": 30},
            client_session_timeout_seconds=30,
            tool_filter={"allowed_tool_names": server.allowed_tools},
        )

    return create


def start_tracing(settings: config.Settings):
    """Trace to MLflow, or not at all. Returns the tracer provider, if there is one."""
    # The Agents SDK uploads traces to OpenAI, whatever LLM is used. Its switch for that,
    # set_tracing_disabled(True), does nothing here: the plugin installs a trace provider
    # of its own, which ignores the switch and keeps the uploader. So remove the uploader.
    set_trace_processors([])
    if settings.mlflow_uri is None:
        os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = (
            "1"  # this one the plugin respects
        )
        return None
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from temporalio.contrib.opentelemetry import create_tracer_provider

    exporter = OTLPSpanExporter(
        endpoint=f"{settings.mlflow_uri.rstrip('/')}/v1/traces",
        headers={
            "x-mlflow-experiment-id": settings.mlflow_experiment_id,
            **settings.mlflow_headers,
        },
        timeout=5,
    )
    provider = create_tracer_provider(resource=Resource({"service.name": AGENT_QUEUE}))
    # Spans still waiting here are lost if the process is killed, hence the short delay.
    delay = int(os.environ.get("TRIAL_SPAN_DELAY_MS", "100"))
    provider.add_span_processor(
        BatchSpanProcessor(exporter, schedule_delay_millis=delay)
    )
    trace.set_tracer_provider(provider)
    return provider


def log_connections(path: str) -> None:
    """Write down every host this process looks up or connects to (criterion 7)."""
    out = open(path, "a", buffering=1)

    def hook(event: str, args: tuple) -> None:
        if event == "socket.getaddrinfo":
            # The async client passes real hostnames as bytes and addresses as text.
            host = args[0]
            out.write(f"{host.decode() if isinstance(host, bytes) else host}\n")
        elif event == "socket.connect" and isinstance(args[1], tuple):
            out.write(f"{args[1][0]}\n")

    sys.addaudithook(hook)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if not os.environ.get(
        "TRIAL_SKIP_ENV_FILE"
    ):  # check.py passes every setting itself
        load_dotenv()
    if path := os.environ.get("TRIAL_CONNECTION_LOG"):
        log_connections(path)
    settings = config.load()
    tracer_provider = start_tracing(settings)

    plugin = OpenAIAgentsPlugin(
        model_provider=OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key,
                max_retries=0,  # Temporal does the retrying
            ),
            use_responses=False,
        ),
        model_params=ModelActivityParameters(
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=RetryPolicy(maximum_attempts=settings.llm_attempts),
        ),
        mcp_servers={
            server.name: mcp_factory(server, settings.max_tool_result_chars)
            for server in settings.mcp_servers
        },
        use_otel_instrumentation=tracer_provider is not None,
    )
    client = await Client.connect(settings.temporal_address, plugins=[plugin])
    with ThreadPoolExecutor(8) as executor:
        worker = Worker(
            client,
            task_queue=os.environ.get("TRIAL_QUEUE", AGENT_QUEUE),
            workflows=[AgentTurnWorkflow],
            activities=[prepare_turn, record_trace],
            activity_executor=executor,
            graceful_shutdown_timeout=timedelta(seconds=15),  # to finish LLM calls
        )
        stop = asyncio.Event()  # Kubernetes sends SIGTERM before it restarts a pod
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        log.info("worker started, tracing to MLflow: %s", tracer_provider is not None)
        async with worker:
            await stop.wait()
    if tracer_provider is not None:
        await asyncio.to_thread(tracer_provider.force_flush, 5000)
    log.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
