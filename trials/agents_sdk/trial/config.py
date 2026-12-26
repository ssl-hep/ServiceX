"""Settings, from the environment (or a .env file, which git ignores)."""

import base64
import json
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class McpServer:
    name: str
    url: str
    token: str | None
    allowed_tools: list[str]


@dataclass(frozen=True)
class Settings:
    temporal_address: str
    llm_base_url: str
    llm_model: str
    llm_api_key: str
    mcp_servers: list[McpServer]
    mlflow_uri: str | None
    mlflow_experiment_id: str
    mlflow_headers: dict[str, str]
    prompt_name: str
    prompt_alias: str
    max_llm_calls: int = 8
    max_tool_result_chars: int = 20_000
    turn_timeout_seconds: int = 300
    llm_attempts: int = 3
    tags: dict[str, str] = field(default_factory=dict)


def _mlflow_headers() -> dict[str, str]:
    """The trace exporter doesn't use the MLflow client, so it needs its own sign-in.
    As in that client, a user name and password come before a token."""
    user = os.environ.get("MLFLOW_TRACKING_USERNAME")
    password = os.environ.get("MLFLOW_TRACKING_PASSWORD")
    if user and password:
        value = base64.b64encode(f"{user}:{password}".encode()).decode()
        return {"Authorization": f"Basic {value}"}
    if token := os.environ.get("MLFLOW_TRACKING_TOKEN"):
        return {"Authorization": f"Bearer {token}"}
    return {}


def load() -> Settings:
    env = os.environ
    servers = [
        McpServer(
            name=entry["name"],
            url=entry["url"],
            token=env.get(entry["token_env"]) if entry.get("token_env") else None,
            allowed_tools=entry["allowed_tools"],
        )
        for entry in json.loads(env.get("TRIAL_MCP_SERVERS") or "[]")
    ]
    return Settings(
        temporal_address=env.get("TEMPORAL_ADDRESS", "localhost:7233"),
        llm_base_url=env["LLM_BASE_URL"],
        llm_model=env["LLM_MODEL"],
        llm_api_key=env.get("LLM_API_KEY", "none"),
        mcp_servers=servers,
        mlflow_uri=env.get("MLFLOW_TRACKING_URI") or None,
        mlflow_experiment_id=env.get("MLFLOW_EXPERIMENT_ID", "0"),
        mlflow_headers=_mlflow_headers(),
        prompt_name=env.get("TRIAL_PROMPT_NAME", "servicex-diagnosis"),
        prompt_alias=env.get("TRIAL_PROMPT_ALIAS", "production"),
        max_llm_calls=int(env.get("TRIAL_MAX_LLM_CALLS", "8")),
        max_tool_result_chars=int(env.get("TRIAL_MAX_TOOL_RESULT_CHARS", "20000")),
        turn_timeout_seconds=int(env.get("TRIAL_TURN_TIMEOUT", "300")),
        llm_attempts=int(env.get("TRIAL_LLM_ATTEMPTS", "3")),
    )
