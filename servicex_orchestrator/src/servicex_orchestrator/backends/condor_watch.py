"""What becomes of a request's HTCondor pilots, as log records.

The orchestrator's log goes to the request's log grid, so this is where a user sees why
nothing is running: no machine yet, or a pilot that failed and is on hold.

It sees only what the pool manager's polls see, so a state that begins and ends between
two of them is missed. What it has logged is in memory: a new orchestrator logs the
current states again.
"""

import logging
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

# The JobStatus values
IDLE = 1
RUNNING = 2
REMOVED = 3
COMPLETED = 4
HELD = 5
TRANSFERRING_OUTPUT = 6
SUSPENDED = 7
# HoldReasonCode of a job whose input files are still being spooled
SPOOLING_HOLD_CODE = 16

ATTRIBUTES = [
    "ClusterId",
    "ProcId",
    "JobStatus",
    "EnteredCurrentStatus",
    "RemoteHost",
    "LastRemoteHost",
    "HoldReason",
    "HoldReasonCode",
    "ServiceXGeneration",
]
LONG_WAIT_SECONDS = 10 * 60
# Requests to remember, so that one that is never closed isn't kept for good
MAX_REQUESTS = 1000


@dataclass
class _Request:
    status: dict[str, int] = field(default_factory=dict)  # by job id
    long_wait: bool = False
    closed: bool = False


class PilotWatcher:
    def __init__(self, schedd: str, logs_dir: Optional[str] = None):
        self.schedd = schedd
        self.logs_dir = logs_dir
        self._requests: OrderedDict[str, _Request] = OrderedDict()

    def open(self, request_id: str) -> None:
        """Pilots are about to be launched."""
        self._request(request_id).closed = False

    def close(self, request_id: str) -> None:
        """We removed the pilots: say nothing more about them."""
        request = self._request(request_id)
        request.closed = True
        request.status = {}

    def _request(self, request_id: str) -> _Request:
        request = self._requests.setdefault(request_id, _Request())
        self._requests.move_to_end(request_id)
        if len(self._requests) > MAX_REQUESTS:
            self._requests.popitem(last=False)
        return request

    def observe(self, request_id: str, jobs: Iterable[Mapping[str, Any]]) -> None:
        """Log what changed since the last call. `jobs` are all of the request's in the
        queue, with ATTRIBUTES."""
        request = self._request(request_id)
        if request.closed:
            return
        before, request.status = request.status, {}
        extra = {"request_id": request_id}
        idle, new_idle = [], 0
        for job in jobs:
            status = job.get("JobStatus")
            if status == HELD and job.get("HoldReasonCode") == SPOOLING_HOLD_CODE:
                continue
            job_id = f"{job.get('ClusterId')}.{job.get('ProcId')}"
            request.status[job_id] = status
            if status == IDLE:
                idle.append((job.get("EnteredCurrentStatus") or time.time(), job_id))
            if status == before.get(job_id):
                continue
            host = _host(job)
            if status == IDLE:
                new_idle += 1
            elif status == RUNNING:
                logger.info("Pilot %s is running on %s", job_id, host, extra=extra)
            elif status == COMPLETED:
                logger.info("Pilot %s finished on %s", job_id, host, extra=extra)
            elif status == HELD:
                logger.warning(
                    "Pilot %s is on hold, last on %s: %s%s",
                    job_id,
                    host,
                    job.get("HoldReason") or "no reason given",
                    self._log_hint(request_id, job),
                    extra=extra,
                )
        if new_idle:
            logger.info(
                "%d pilots are waiting for a machine on %s",
                new_idle,
                self.schedd,
                extra=extra,
            )
        self._check_long_wait(request, idle, extra)
        for job_id in before.keys() - request.status.keys():
            # We remove a held pilot ourselves, and a finished one's time runs out
            if before[job_id] not in (HELD, COMPLETED, REMOVED):
                logger.warning(
                    "Pilot %s left the queue without finishing", job_id, extra=extra
                )

    def _check_long_wait(
        self, request: _Request, idle: list[tuple[float, str]], extra: dict
    ) -> None:
        """Once per wait, not on every poll."""
        long = sorted(i for i in idle if time.time() - i[0] > LONG_WAIT_SECONDS)
        if long and not request.long_wait:
            logger.warning(
                "%d pilots have waited for a machine for more than %d minutes. To see "
                "why: condor_q -name %s -better-analyze %s",
                len(long),
                LONG_WAIT_SECONDS // 60,
                self.schedd,
                long[0][1],
                extra=extra,
            )
        request.long_wait = bool(long)

    def _log_hint(self, request_id: str, job: Mapping[str, Any]) -> str:
        generation = job.get("ServiceXGeneration")
        if not self.logs_dir or generation is None:
            return ""
        name = pilot_name(request_id, generation, job["ClusterId"], job["ProcId"])
        return f" (log: {self.logs_dir}/{request_id}/{name}.log)"


def pilot_name(request_id: str, generation: Any, cluster: Any, proc: Any) -> str:
    return f"transformer-{request_id}-{generation}-{cluster}-{proc}"


def _host(job: Mapping[str, Any]) -> str:
    """The machine, without the slot"""
    slot = job.get("RemoteHost") or job.get("LastRemoteHost") or "an unknown machine"
    return str(slot).rpartition("@")[2]
