"""The interface between the orchestrator and whatever runs transformer pilots.

PoolManagerWorkflow only ever asks three things of a backend: how many of a
request's pilots are still alive, to start some more, and to remove them all. The
request workflow also asks it to clean up what the request left behind. Kubernetes
Jobs (`kubernetes_job.py`) and HTCondor jobs (`htcondor.py`) implement it, with the same
workflows (plan §4.4, §4.5).

Those methods must be idempotent: the activities that call them are retried. The worker
calls `check_access` once, before it takes any work.
"""

from typing import Protocol

from servicex_orchestrator.models import PoolSpec


def pilot_job_name(request_id: str, generation: int, index: int) -> str:
    """Deterministic per (generation, index), so a retried launch can't add pilots."""
    return f"transformer-{request_id}-{generation}-{index}"


class BackendUnavailable(RuntimeError):
    """What runs the pilots can't be reached, or refuses us."""


class WorkerBackend(Protocol):
    async def check_access(self) -> None:
        """Raise BackendUnavailable if no pilot could be launched, so that a bad
        credential ends the orchestrator at start-up and not at its first request."""
        ...

    async def count_live_pilots(self, request_id: str) -> int:
        """Pilots of the request that haven't finished, pending ones included."""
        ...

    async def launch_pilots(self, spec: PoolSpec, count: int, generation: int) -> None:
        """Start `count` pilots, marked with `generation`. A pilot of that generation
        that an earlier attempt already started counts as success."""
        ...

    async def delete_pool(self, request_id: str) -> None:
        """Remove every pilot of the request. Nothing to remove is success."""
        ...

    async def cleanup_request(self, request_id: str) -> None:
        """Remove what the request left behind: leftover pilots and its
        generated-code directory. Nothing to remove is success."""
        ...
