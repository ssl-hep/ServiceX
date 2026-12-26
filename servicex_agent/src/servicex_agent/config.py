import base64
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

# How much of the snapshot the LLM gets (question.py)
MINIMAL = "minimal"
FULL = "full"


class SettingsError(Exception):
    """The settings make no sense. The worker doesn't start with them."""


@dataclass(frozen=True)
class TurnLimits:
    """What one turn may use."""

    # Attempts that fail count too. One is kept for an answer when the rest are used up.
    llm_calls: int = 12
    # Input and output of all calls together
    tokens: int = 100_000
    seconds: int = 300

    def check(self) -> None:
        if self.llm_calls < 2:
            raise SettingsError("AGENT_LLM_CALLS_PER_TURN must be at least 2")
        if self.tokens < 40_000:
            # The question alone can have half of that, and each answer may have 8,000.
            raise SettingsError("AGENT_TOKENS_PER_TURN must be at least 40000")
        if not 30 <= self.seconds <= 720:
            # The app gives up on a turn after 15 minutes, and the reply has to be saved.
            raise SettingsError("AGENT_SECONDS_PER_TURN must be from 30 to 720")


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes")


def _check_url(name: str, url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SettingsError(f"{name} must be a http or https URL")
    if parts.username is not None or parts.password is not None:
        # Without the value: this ends up in the log.
        raise SettingsError(f"{name} must not contain a login. Use a Secret for it")


def _mlflow_headers(env: Mapping[str, str]) -> dict[str, str]:
    """The sign-in for the trace exporter. MLflow's own client reads the same variables,
    and also prefers a user name and password to a token."""
    user = (env.get("MLFLOW_TRACKING_USERNAME") or "").strip()
    password = (env.get("MLFLOW_TRACKING_PASSWORD") or "").strip()
    token = (env.get("MLFLOW_TRACKING_TOKEN") or "").strip()
    if user and password:
        login = base64.b64encode(f"{user}:{password}".encode()).decode()
        return {"Authorization": f"Basic {login}"}
    return {"Authorization": f"Bearer {token}"} if token else {}


@dataclass(frozen=True)
class Settings:
    """The agent worker's settings, read from the environment."""

    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    log_level: str = "INFO"

    # A Chat Completions endpoint, up to the "/v1"
    llm_base_url: str = ""
    llm_model: str = ""
    # Empty for an endpoint without a key
    llm_api_key: str = field(default="", repr=False)
    llm_send: str = MINIMAL
    limits: TurnLimits = TurnLimits()

    # Where the prompt comes from and the traces go. Empty for neither
    mlflow_tracking_uri: str = ""
    mlflow_experiment_id: str = "0"
    mlflow_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    prompt_name: str = "servicex-diagnosis"
    prompt_alias: str = "production"
    # For the traces: which agent wrote this
    agent_version: str = ""

    # Canned answers from stub.py, for tests and for work on the page. Never a fallback:
    # without it, and without a language model, the worker doesn't start.
    stub: bool = False
    # How long the stub thinks before it answers
    stub_delay_seconds: float = 2.0
    # The stub fails this many attempts at each diagnosis before it answers, to try out
    # the page's error and its Retry button
    stub_fail_attempts: int = 0

    @property
    def mlflow(self) -> bool:
        return bool(self.mlflow_tracking_uri)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        def number(name: str, default, type_=int):
            try:
                return type_(env.get(name) or default)
            except ValueError:
                raise SettingsError(f"{name} must be a number") from None

        settings = cls(
            temporal_address=env.get("TEMPORAL_ADDRESS") or cls.temporal_address,
            temporal_namespace=env.get("TEMPORAL_NAMESPACE") or cls.temporal_namespace,
            log_level=(env.get("LOG_LEVEL") or cls.log_level).upper(),
            llm_base_url=(env.get("LLM_BASE_URL") or "").strip(),
            llm_model=(env.get("LLM_MODEL") or "").strip(),
            # A Secret made from a file often ends with a newline.
            llm_api_key=(env.get("LLM_API_KEY") or "").strip(),
            llm_send=env.get("AGENT_LLM_SEND") or cls.llm_send,
            limits=TurnLimits(
                llm_calls=number("AGENT_LLM_CALLS_PER_TURN", TurnLimits.llm_calls),
                tokens=number("AGENT_TOKENS_PER_TURN", TurnLimits.tokens),
                seconds=number("AGENT_SECONDS_PER_TURN", TurnLimits.seconds),
            ),
            mlflow_tracking_uri=(env.get("MLFLOW_TRACKING_URI") or "").strip(),
            mlflow_experiment_id=env.get("MLFLOW_EXPERIMENT_ID")
            or cls.mlflow_experiment_id,
            mlflow_headers=_mlflow_headers(env),
            prompt_name=env.get("AGENT_PROMPT_NAME") or cls.prompt_name,
            prompt_alias=env.get("AGENT_PROMPT_ALIAS") or cls.prompt_alias,
            agent_version=env.get("AGENT_VERSION") or "",
            stub=_flag(env.get("AGENT_STUB")),
            stub_delay_seconds=number(
                "AGENT_STUB_DELAY_SECONDS", cls.stub_delay_seconds, float
            ),
            stub_fail_attempts=number(
                "AGENT_STUB_FAIL_ATTEMPTS", cls.stub_fail_attempts
            ),
        )
        settings.check()
        return settings

    def check(self) -> None:
        """Raise SettingsError if the worker can't work with these."""
        if self.stub:
            if self.llm_base_url or self.llm_model:
                raise SettingsError(
                    "Set either LLM_BASE_URL and LLM_MODEL, or AGENT_STUB, not both"
                )
            return
        if not self.llm_base_url or not self.llm_model:
            raise SettingsError(
                "Nothing to answer with. Set LLM_BASE_URL and LLM_MODEL, or "
                "AGENT_STUB=true for canned answers"
            )
        _check_url("LLM_BASE_URL", self.llm_base_url)
        if not all("!" <= char <= "~" for char in self.llm_api_key):
            raise SettingsError("LLM_API_KEY contains spaces or special characters")
        if self.llm_send not in (MINIMAL, FULL):
            raise SettingsError(f"AGENT_LLM_SEND must be {MINIMAL} or {FULL}")
        self.limits.check()
        if self.mlflow:
            _check_url("MLFLOW_TRACKING_URI", self.mlflow_tracking_uri)
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", self.prompt_name):
                # With its version it has to fit in a column of 64 characters.
                raise SettingsError(
                    "AGENT_PROMPT_NAME must be up to 40 letters, digits, '-', '_' or '.'"
                )
