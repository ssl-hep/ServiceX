"""One trace per turn in MLflow, or none at all.

The plugin turns the Agents SDK's spans into OpenTelemetry ones, and these go to MLflow in
batches, in the background. So MLflow can be slow or down, and the turn doesn't notice.
"""

import logging
import os
from dataclasses import dataclass, field

import mlflow
from agents import set_trace_processors
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from temporalio import activity
from temporalio.contrib.opentelemetry import create_tracer_provider
from temporalio.exceptions import ApplicationError

from servicex_agent.config import Settings
from servicex_agent.contract import TASK_QUEUE

logger = logging.getLogger(__name__)

EXPORT_SECONDS = 5
# Spans that still wait are lost when the pod is killed, hence the short delay.
EXPORT_DELAY_MS = 100


def start_tracing(settings: Settings):
    """Returns the tracer provider, or None without MLflow. Before `llm.build_plugin`.

    The Agents SDK uploads its traces to OpenAI, whatever LLM is used. Its own switch,
    set_tracing_disabled(True), has no effect here, because the plugin installs a trace
    provider that ignores it. So take out the uploader, and without MLflow also set the
    variable that the plugin does respect.
    """
    set_trace_processors([])
    if not settings.mlflow:
        os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "1"
        return None
    os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "0"
    # For the whole process: some of MLflow's calls ignore the address of their client,
    # and would then use files in the current directory.
    mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
    # It follows no redirects, which could take the chat to another host.
    exporter = OTLPSpanExporter(
        endpoint=f"{settings.mlflow_tracking_uri.rstrip('/')}/v1/traces",
        headers={
            "x-mlflow-experiment-id": settings.mlflow_experiment_id,
            **settings.mlflow_headers,
        },
        timeout=EXPORT_SECONDS,
    )
    provider = create_tracer_provider(resource=Resource({"service.name": TASK_QUEUE}))
    provider.add_span_processor(
        BatchSpanProcessor(exporter, schedule_delay_millis=EXPORT_DELAY_MS)
    )
    trace.set_tracer_provider(provider)
    return provider


def trace_id(span: trace.Span) -> str | None:
    """As MLflow names it. None if nothing is traced."""
    context = span.get_span_context()
    return f"tr-{context.trace_id:032x}" if context.is_valid else None


@dataclass
class TraceRecord:
    trace_id: str
    tags: dict[str, str] = field(default_factory=dict)
    # "<name>/<version>" of a prompt in MLflow. None for the one in the image.
    prompt: str | None = None


class Tracing:
    @activity.defn
    def record_trace(self, record: TraceRecord) -> None:
        """Tag the trace and link its prompt. Fails until the trace has arrived, and is
        then retried: another worker may have a part of it."""
        try:
            trace.get_tracer_provider().force_flush(EXPORT_SECONDS * 1000)
            client = mlflow.MlflowClient()
            for key, value in record.tags.items():
                client.set_trace_tag(record.trace_id, key, value)
            if record.prompt:
                name, version = record.prompt.rsplit("/", 1)
                client.link_prompt_versions_to_trace(
                    [client.get_prompt_version(name, version)], record.trace_id
                )
        except Exception as err:
            # Without its text, which is whatever the server said
            raise ApplicationError(
                "MLflow didn't take the tags", type=type(err).__name__
            ) from None
