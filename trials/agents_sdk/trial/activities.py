"""Activities of our own. The plugin supplies the ones for LLM and MCP calls."""

from dataclasses import dataclass
from functools import cache
from pathlib import Path

from temporalio import activity

from . import config

BUILT_IN_VERSION = "built-in"
BUILT_IN_PROMPT = Path(__file__).with_name("prompt.md").read_text().strip()


@dataclass
class TurnSetup:
    prompt: str
    prompt_version: str
    model: str
    mcp_servers: list[str]
    max_llm_calls: int
    turn_timeout_seconds: int
    mlflow: bool


@dataclass
class TraceRecord:
    trace_id: str
    prompt_version: str
    request_id: str
    turn: int


@cache
def _settings() -> config.Settings:
    return config.load()


@activity.defn
def prepare_turn(prompt_version: str | None) -> TurnSetup:
    """Pin the prompt, and pass the workflow the settings it may see. No secrets."""
    settings = _settings()
    prompt, version = _prompt(settings, prompt_version)
    return TurnSetup(
        prompt=prompt,
        prompt_version=version,
        model=settings.llm_model,
        mcp_servers=[server.name for server in settings.mcp_servers],
        max_llm_calls=settings.max_llm_calls,
        turn_timeout_seconds=settings.turn_timeout_seconds,
        mlflow=settings.mlflow_uri is not None,
    )


def _prompt(settings: config.Settings, version: str | None) -> tuple[str, str]:
    if settings.mlflow_uri is None or version == BUILT_IN_VERSION:
        return BUILT_IN_PROMPT, BUILT_IN_VERSION
    import mlflow

    uri = (
        f"prompts:/{settings.prompt_name}/{version}"
        if version
        else f"prompts:/{settings.prompt_name}@{settings.prompt_alias}"
    )
    try:
        prompt = mlflow.genai.load_prompt(uri, link_to_model=False)
        return prompt.template, str(prompt.version)
    except Exception as err:
        activity.logger.warning("Using the built-in prompt, %s failed: %s", uri, err)
        return BUILT_IN_PROMPT, BUILT_IN_VERSION


@activity.defn
def record_trace(record: TraceRecord) -> None:
    """Tag the trace and link its prompt. Fails, and is retried, until the trace arrives."""
    from mlflow import MlflowClient

    settings = _settings()
    client = MlflowClient()
    tags = {
        "servicex.request_id": record.request_id,
        "servicex.turn": str(record.turn),
        "servicex.prompt_version": record.prompt_version,
        "servicex.mcp_servers": ",".join(s.name for s in settings.mcp_servers),
    }
    for key, value in tags.items():
        client.set_trace_tag(record.trace_id, key, value)
    if record.prompt_version != BUILT_IN_VERSION:
        prompt = client.get_prompt_version(settings.prompt_name, record.prompt_version)
        client.link_prompt_versions_to_trace([prompt], record.trace_id)
