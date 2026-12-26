import os
from collections.abc import Mapping
from dataclasses import dataclass


class SettingsError(Exception):
    """The settings make no sense. The worker doesn't start with them."""


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class Settings:
    """The agent worker's settings, read from the environment."""

    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    log_level: str = "INFO"
    # Canned answers from stub.py, for tests and for work on the page. Never a fallback:
    # without it, and without anything else to answer with, the worker doesn't start.
    stub: bool = False
    # How long the stub thinks before it answers
    stub_delay_seconds: float = 2.0
    # The stub fails this many attempts at each diagnosis before it answers, to try out
    # the page's error and its Retry button
    stub_fail_attempts: int = 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        settings = cls(
            temporal_address=env.get("TEMPORAL_ADDRESS") or cls.temporal_address,
            temporal_namespace=env.get("TEMPORAL_NAMESPACE") or cls.temporal_namespace,
            log_level=(env.get("LOG_LEVEL") or cls.log_level).upper(),
            stub=_flag(env.get("AGENT_STUB")),
            stub_delay_seconds=float(
                env.get("AGENT_STUB_DELAY_SECONDS") or cls.stub_delay_seconds
            ),
            stub_fail_attempts=int(
                env.get("AGENT_STUB_FAIL_ATTEMPTS") or cls.stub_fail_attempts
            ),
        )
        settings.check()
        return settings

    def check(self) -> None:
        """Raise SettingsError if the worker can't work with these."""
        if not self.stub:
            raise SettingsError(
                "Nothing to answer with. Set AGENT_STUB=true for canned answers"
            )
