"""Dataclasses passed between the workflows and activities.

Temporal serializes these as JSON, so every field must be JSON-friendly. Renaming a
field changes the wire format of running workflows, so treat field names as an API.
"""

from dataclasses import dataclass, field
from typing import Any, Optional

# Dataset lookup outcomes reported to subscribers by lookup_finished(status)
LOOKUP_COMPLETE = "complete"
LOOKUP_DOES_NOT_EXIST = "does_not_exist"
LOOKUP_BAD_NAME = "bad_name"
LOOKUP_INTERNAL_FAILURE = "internal_failure"
# The app's DatasetStatus values for a lookup that ended without files
LOOKUP_FAILURE_STATUSES = (
    LOOKUP_DOES_NOT_EXIST,
    LOOKUP_BAD_NAME,
    LOOKUP_INTERNAL_FAILURE,
)

# Error types a DID finder raises that must not be retried (plan §5.1)
DATASET_NOT_FOUND = "DatasetNotFound"
BAD_DID = "BadDID"
AUTH_FAILED = "AuthFailed"

# Raised (non-retryable) by the dataset activities when the request's dataset row is
# gone. The app never deletes datasets, so this means someone did by hand.
DATASET_MISSING = "DatasetMissing"

# Error types a transform worker raises (plan §5.2)
TRANSIENT_IO = "TransientIO"
FILE_FAILED = "FileFailed"
TRANSFORM_CODE_ERROR = "TransformCodeError"

# Request statuses, matching servicex_app.models.TransformStatus names
REQUEST_RUNNING = "running"
REQUEST_COMPLETE = "complete"
REQUEST_FATAL = "fatal"
REQUEST_BAD_DATASET = "bad_dataset"
REQUEST_CANCELED = "canceled"

# How a turn of the diagnosis agent ended, as saved with its reply
TURN_READY = "ready"
TURN_FAILED = "failed"
# ApplicationError type for a turn that isn't the diagnosis' current one any more: it was
# retried or followed up, or the request was purged. Nothing is left to do.
TURN_GONE = "TurnGone"

FILE_SUCCESS = "success"
FILE_FAILURE = "failure"


@dataclass
class GetDatasetInput:
    request_id: str
    did_hash: str
    did: str
    did_scheme: str
    dataset_id: int


@dataclass
class DatasetInfo:
    dataset_id: int
    lookup_status: str
    n_files_known: int
    # Highest files.id in the dataset. Only meaningful once the lookup is complete.
    max_file_id: int = 0


@dataclass
class LookupInput:
    did_hash: str
    did: str
    did_scheme: str
    dataset_id: int


@dataclass
class StartLookupInput:
    lookup: LookupInput
    subscriber_workflow_id: str


@dataclass
class LookupSummary:
    n_files: int
    max_file_id: int
    size_bytes: int = 0
    events: int = 0


@dataclass
class MarkDatasetFailedInput:
    dataset_id: int
    status: str
    message: str


@dataclass
class RecordWorkflowInput:
    request_id: str
    workflow_id: str
    workflow_run_id: str


@dataclass
class MarkRequestRunningInput:
    request_id: str
    # How many files the request will transform: the dataset's file count
    files: int


@dataclass
class FileRef:
    file_id: int
    file_key: str
    replicas: list[str]


@dataclass
class ClaimBatchInput:
    request_id: str
    dataset_id: int
    after: int
    up_to: int
    limit: int


@dataclass
class TransformSpec:
    """What a transform worker needs to know about the request, besides the file."""

    request_id: str
    result_destination: str
    result_format: str


@dataclass
class FileBatchInput:
    spec: TransformSpec
    batch_number: int
    files: list[FileRef]


@dataclass
class TransformFileInput:
    spec: TransformSpec
    file: FileRef


@dataclass
class FileResult:
    file_id: int
    status: str
    object_name: Optional[str] = None
    replica_used: Optional[str] = None
    events: int = 0
    bytes: int = 0
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    # Wall time the transform took; 0 when unknown (e.g. a file that failed for good)
    transform_seconds: float = 0.0


@dataclass
class RecordFileResultInput:
    request_id: str
    result: FileResult


@dataclass
class BatchResult:
    batch_number: int
    files_completed: int = 0
    files_failed: int = 0
    code_errors: int = 0
    # Summed over the batch's successful files
    events: int = 0
    bytes: int = 0


@dataclass
class RequestProgressInput:
    """The request's running totals, as absolute values the workflow holds."""

    request_id: str
    files_completed: int
    files_failed: int
    total_events: int = 0
    total_bytes: int = 0


@dataclass
class FinalizeInput:
    request_id: str
    status: str
    files_completed: int
    files_failed: int
    message: Optional[str] = None
    total_events: int = 0
    total_bytes: int = 0


@dataclass
class PoolSpec:
    """Everything needed to build a transformer pilot (Job) for the request."""

    request_id: str
    image: str
    # The request's directory under the generated-code volume root
    generated_code_dir: str
    transformer_language: str
    transformer_command: str
    result_destination: str
    result_format: str


@dataclass
class PoolState:
    """Carried across PoolManagerWorkflow continue-as-new."""

    outstanding: int = 0
    generation: int = 0
    # Sequence number of the last backlog signal applied, so a stale one is ignored
    backlog_seq: int = 0


@dataclass
class PoolInput:
    spec: PoolSpec
    max_workers: int
    reconcile_seconds: float = 30.0
    max_iterations: int = 500
    state: PoolState = field(default_factory=PoolState)


@dataclass
class LaunchPilotsInput:
    spec: PoolSpec
    count: int
    generation: int


@dataclass
class ReserveWorkersInput:
    """A pool's report to the worker budget, sent on every reconcile."""

    request_id: str
    # Where the budget signals `wake` when slots free up for this pool
    pool_workflow_id: str
    # Pilots the pool wants: min(outstanding, max_workers)
    demand: int
    # Pilots of the request that haven't finished, pending ones included
    live: int
    # How often the pool reports when nothing changes
    reconcile_seconds: float
    # Drop the pool if it hasn't reported for this long
    lease_seconds: float
    # The cluster-wide cap. Filled in by the reserve_workers activity from its settings.
    cap: int = 0


@dataclass
class PoolLease:
    """What WorkerBudgetWorkflow knows about one pool. `last_seen` is on the budget's
    lease clock; the other times are epoch seconds."""

    request_id: str
    pool_workflow_id: str
    demand: int
    live: int
    # The last allowance returned to the pool. It may launch up to this many.
    granted: int
    first_seen: float
    last_seen: float
    lease_seconds: float
    # Since when the pool has wanted pilots but been granted none
    starved_since: Optional[float] = None
    starved_warned: bool = False
    # Signaled `wake` and hasn't reported since
    woken: bool = False


@dataclass
class WorkerBudgetState:
    """Carried across WorkerBudgetWorkflow continue-as-new."""

    cap: int = 0
    # Oldest pool first: older requests get slots first
    leases: list[PoolLease] = field(default_factory=list)
    # Pool workflow ids still to be signaled `wake`
    pending_wakes: list[str] = field(default_factory=list)
    # When any pool last reported, in epoch seconds
    last_report: float = 0.0
    # The lease clock: real time, except that an outage advances it by one reconcile
    lease_clock: float = 0.0


@dataclass
class WorkerBudgetInput:
    state: WorkerBudgetState = field(default_factory=WorkerBudgetState)


@dataclass
class TransformRequestState:
    """Carried across TransformRequestWorkflow continue-as-new."""

    initialized: bool = False
    dataset_id: int = 0
    cursor: int = 0
    hwm: int = 0
    lookup_status: Optional[str] = None
    pool_started: bool = False
    # Set once the request's file count is recorded (mark_request_running), or
    # known to be zero, so it is done once across continue-as-new
    files_recorded: bool = False
    backlog_seq: int = 0
    batches_started: int = 0
    files_dispatched: int = 0
    files_completed: int = 0
    files_failed: int = 0
    total_events: int = 0
    total_bytes: int = 0


@dataclass
class TransformRequestTuning:
    """Knobs for TransformRequestWorkflow. Tests shrink them to hit edge cases."""

    batch_size: int = 500
    max_concurrent_batches: int = 4
    batches_per_run: int = 50
    pool_reconcile_seconds: float = 30.0


@dataclass
class TransformRequestStatus:
    """Answer to the `status` query. For debugging; the DB stays the source of truth."""

    dataset_id: int
    cursor: int
    hwm: int
    lookup_status: Optional[str]
    batches_in_flight: int
    files_dispatched: int
    files_completed: int
    files_failed: int


@dataclass
class TransformRequestResult:
    request_id: str
    status: str
    files_completed: int
    files_failed: int


@dataclass
class TransformRequestInput:
    """Input of TransformRequestWorkflow.

    The ServiceX app sends this as a plain JSON object without importing this package
    (`servicex_app/temporal_adaptor.py`), so the field names are a contract with it.

    `tuning` and `state` are internal: the app leaves them out. Workflow arguments
    are decoded by type only when their count matches the run() signature, so they
    ride in this one argument rather than as extra parameters.
    """

    request_id: str
    did: str
    did_scheme: str
    dataset_id: int
    image: str
    # The request's directory under the generated-code volume root
    generated_code_dir: str
    transformer_language: str
    transformer_command: str
    result_destination: str
    result_format: str
    max_workers: int
    tuning: TransformRequestTuning = field(default_factory=TransformRequestTuning)
    # Set only when the workflow continues as new
    state: Optional[TransformRequestState] = None


# ----- the diagnosis agent (plan §8) --------------------------------------------------
# servicex_agent has its own copy of these (servicex_agent/contract.py), which a test
# there compares with this one. The agent may run with another data converter, so keep to
# plain JSON types.


@dataclass
class AgentTurnInput:
    """Which turn to run. Also the input of AgentTurnWorkflow, which the app starts."""

    request_id: str
    turn: int
    attempt: int
    # Tells the agent where to find read_turn_context and record_reply
    orchestrator_queue: str = "servicex-orchestrator"


@dataclass
class HistoryMessage:
    """An earlier message of the chat."""

    turn: int
    role: str  # "user" or "assistant"
    content: str
    # The agent's own record of its turn. None for the user's messages, and for a turn
    # that was left out to keep the history small.
    items: Optional[list[Any]] = None


@dataclass
class TurnContext:
    """What the agent is told about a turn."""

    issue: str
    snapshot: dict[str, Any]
    # What the user asks. None on turn 0, the diagnosis itself.
    message: Optional[str] = None
    # Set after turn 0, so a chat keeps the prompt it started with
    prompt_version: Optional[str] = None
    history: list[HistoryMessage] = field(default_factory=list)


@dataclass
class TurnReply:
    """How a turn ended, for record_reply."""

    request_id: str
    turn: int
    attempt: int
    status: str  # TURN_READY or TURN_FAILED
    content: str
    # The lookups behind the answer, as the user may see them:
    # [{"name": "rucio_list_dids", "input": "mc23:foo*", "ok": true}]
    tools: list[dict[str, Any]] = field(default_factory=list)
    items: Optional[list[Any]] = None
    prompt_version: Optional[str] = None
    trace_id: Optional[str] = None
