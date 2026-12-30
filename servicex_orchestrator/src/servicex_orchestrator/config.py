import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Optional

DEFAULT_TASK_QUEUE = "servicex-orchestrator"

# What runs transformer pilots (WORKER_BACKEND)
KUBERNETES_BACKEND = "kubernetes"
HTCONDOR_BACKEND = "htcondor"
WORKER_BACKENDS = (KUBERNETES_BACKEND, HTCONDOR_BACKEND)


def did_finder_task_queue(scheme: str) -> str:
    """The queue the DID finder for `scheme` polls for `lookup_dataset`."""
    return f"did-finder-{scheme}"


def transform_task_queue(request_id: str) -> str:
    """The queue a request's transformer pilots poll for `transform_file`."""
    return f"transform-{request_id}"


# The singleton that shares MAX_TOTAL_WORKERS between the request pools
WORKER_BUDGET_WORKFLOW_ID = "worker-budget"


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the orchestrator worker, read from the environment."""

    temporal_address: str
    temporal_namespace: str
    task_queue: str
    log_level: str
    # The release's Vector aggregator. Logs go only to stdout when unset.
    vector_host: Optional[str] = None
    vector_port: Optional[int] = None
    instance_name: str = "Unknown"
    # The ServiceX Postgres, as the orchestrator's own restricted role. Kept out of
    # repr() because it holds the password. The worker doesn't start without it.
    database_url: Optional[str] = field(default=None, repr=False)
    # Connection pool per replica: at most pool size + overflow connections each.
    db_pool_size: int = 5
    db_max_overflow: int = 5
    # `kubernetes` creates a Job per pilot; `htcondor` submits a job per pilot to an
    # HTCondor pool. Both read the pilots' settings from `transformer_config_file`.
    worker_backend: str = KUBERNETES_BACKEND
    transformer_config_file: Optional[str] = None
    # Most transformer pilots running at once across every request, handed out in
    # request order by WorkerBudgetWorkflow. 0 for no cluster-wide cap.
    max_total_workers: int = 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        return cls(
            temporal_address=env.get("TEMPORAL_ADDRESS", "localhost:7233"),
            temporal_namespace=env.get("TEMPORAL_NAMESPACE", "default"),
            task_queue=env.get("TEMPORAL_TASK_QUEUE", DEFAULT_TASK_QUEUE),
            log_level=env.get("LOG_LEVEL", "INFO").upper(),
            vector_host=env.get("VECTOR_HOST") or None,
            vector_port=int(env["VECTOR_PORT"]) if env.get("VECTOR_PORT") else None,
            instance_name=env.get("INSTANCE_NAME", "Unknown"),
            database_url=env.get("DATABASE_URL") or None,
            db_pool_size=int(env.get("DB_POOL_SIZE", "5")),
            db_max_overflow=int(env.get("DB_MAX_OVERFLOW", "5")),
            worker_backend=env.get("WORKER_BACKEND", KUBERNETES_BACKEND)
            .strip()
            .lower(),
            transformer_config_file=env.get("TRANSFORMER_CONFIG_FILE") or None,
            max_total_workers=int(env.get("MAX_TOTAL_WORKERS") or 0),
        )
