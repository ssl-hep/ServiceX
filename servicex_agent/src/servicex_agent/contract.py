"""What the agent shares with the orchestrator and the app. Treat it as an API.

The app starts `AgentTurnWorkflow` by name, with the fields of AgentTurnInput. The
workflow gets everything else, and saves its reply, through two activities on the
orchestrator's queue. The orchestrator has its own copy of these dataclasses
(`servicex_orchestrator/models.py`); tests/test_contract.py compares the two.

Only plain JSON types belong here: the agent's worker uses the Pydantic data converter of
the OpenAI Agents plugin (plan §8.5), and the others use Temporal's default.
"""

from dataclasses import dataclass, field
from typing import Any, Optional

TASK_QUEUE = "servicex-agent"

# Activities on the orchestrator's queue
READ_TURN_CONTEXT = "read_turn_context"
RECORD_REPLY = "record_reply"

TURN_READY = "ready"
TURN_FAILED = "failed"
# ApplicationError type for a turn that isn't the diagnosis' current one any more
TURN_GONE = "TurnGone"


@dataclass
class AgentTurnInput:
    request_id: str
    # 0 for the diagnosis itself, then one for each message from the user
    turn: int
    # Counts the tries of this turn
    attempt: int
    # Where the two activities are served
    orchestrator_queue: str = "servicex-orchestrator"


@dataclass
class HistoryMessage:
    turn: int
    role: str  # "user" or "assistant"
    content: str
    # What an earlier turn saved as `items`. None for the user's messages, and for a turn
    # that was left out to keep the history small.
    items: Optional[list[Any]] = None


@dataclass
class TurnContext:
    issue: str
    # What the app knew about the failure when the user asked for the diagnosis
    snapshot: dict[str, Any]
    # What the user asks. None on turn 0.
    message: Optional[str] = None
    prompt_version: Optional[str] = None
    history: list[HistoryMessage] = field(default_factory=list)


@dataclass
class TurnReply:
    request_id: str
    turn: int
    attempt: int
    status: str  # TURN_READY or TURN_FAILED
    content: str
    # The lookups behind the answer. The user sees these:
    # {"name": "rucio_list_dids", "input": "mc23:foo*", "ok": true, "result": "<its start>",
    #  "characters": 45210, "cut": true}. `ok` is false if the tool returned an error.
    # Without an answer: {"name", "input", "ok": false, "error": "GatewayTimeout"}
    # A server that couldn't be used, or not to the end:
    # {"name": "<server>", "input": "", "ok": false, "unavailable": true, "error": "..."}
    tools: list[dict[str, Any]] = field(default_factory=list)
    # The agent's own record of the turn, given back as history. The user never sees it.
    items: Optional[list[Any]] = None
    prompt_version: Optional[str] = None
    trace_id: Optional[str] = None


@dataclass
class AgentTurnResult:
    """How the workflow ended, for whoever looks at it in Temporal. The answer itself is
    in the database."""

    status: str  # TURN_READY, TURN_FAILED or TURN_GONE
