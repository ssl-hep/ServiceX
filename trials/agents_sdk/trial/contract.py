"""What the orchestrator and the agent worker share. Plain dataclasses, no agent imports.

The orchestrator uses Temporal's default data converter and the agent worker a Pydantic
one, so only simple JSON types belong here.
"""

from dataclasses import dataclass, field
from typing import Any

AGENT_QUEUE = "servicex-agent"
ORCHESTRATOR_QUEUE = "servicex-orchestrator"


@dataclass
class TurnInput:
    request_id: str
    turn: int
    message: str
    # The items of the earlier turns, as the last TurnResult returned them.
    history: list[dict[str, Any]] = field(default_factory=list)
    # Set after turn 0, so a chat keeps the prompt it started with.
    prompt_version: str | None = None


@dataclass
class TurnResult:
    status: str  # "ready" or "failed"
    answer: str
    items: list[dict[str, Any]]
    prompt_version: str
    trace_id: str | None = None
    note: str | None = None  # why a turn was degraded or failed; for us, not the user
