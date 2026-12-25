"""The orchestrator's bookkeeping on the `requests` row, from submit to finish.

It writes only its own `requests` columns (see the README, "One writer per column"),
one idempotent statement per activity. The workflow holds the counters and the status
and passes them in as absolute values. (record_file_result also moves the counters,
a file at a time, while the request runs.)
"""

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity

from servicex_orchestrator.activities.datasets import USER_LOOKUP_ERRORS, utc_now
from servicex_orchestrator.db.tables import datasets, requests
from servicex_orchestrator.models import (
    REQUEST_BAD_DATASET,
    REQUEST_RUNNING,
    FinalizeInput,
    MarkRequestRunningInput,
    RecordWorkflowInput,
    RequestProgressInput,
)

# Statuses of a request that hasn't finished. mark_request_running touches only
# these, so it never revives a request that already finished or was canceled.
# "running" is among them: submit already sets it for a complete dataset, and the
# file count still has to be written.
NOT_FINISHED = ("submitted", "pending_lookup", "lookup", "running")


def _lookup_error():
    """The text of the request's failed lookup, or NULL if there is none to show.

    The dataset's status is checked again because another request may have restarted the
    lookup since. Its row could then hold the text of an internal_failure.
    """
    return (
        select(func.nullif(datasets.c.lookup_error, ""))
        .where(
            datasets.c.id == requests.c.did_id,
            datasets.c.lookup_status.in_(USER_LOOKUP_ERRORS),
        )
        .correlate(requests)
        .scalar_subquery()
    )


class RequestActivities:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    @activity.defn
    async def record_request_workflow(self, input: RecordWorkflowInput) -> None:
        statement = (
            update(requests)
            .where(requests.c.request_id == input.request_id)
            .values(
                workflow_id=input.workflow_id,
                workflow_run_id=input.workflow_run_id,
            )
        )
        async with self.engine.begin() as conn:
            result = await conn.execute(statement)
        if result.rowcount == 0:
            activity.logger.warning(
                "No request %s to record workflow %s on",
                input.request_id,
                input.workflow_id,
            )

    @activity.defn
    async def mark_request_running(self, input: MarkRequestRunningInput) -> None:
        statement = (
            update(requests)
            .where(
                requests.c.request_id == input.request_id,
                requests.c.status.in_(NOT_FINISHED),
            )
            .values(status=REQUEST_RUNNING, files=input.files)
        )
        async with self.engine.begin() as conn:
            result = await conn.execute(statement)
        if result.rowcount:
            activity.logger.info(
                "Request %s running with %d files", input.request_id, input.files
            )
        else:
            activity.logger.info(
                "Request %s not marked running: missing, or already finished",
                input.request_id,
            )

    @activity.defn
    async def record_request_progress(self, input: RequestProgressInput) -> None:
        """Write the request's running totals while it runs.

        Absolute values, but never lower than what is there: batches finish
        concurrently, so two of these (or a late zombie attempt) can land out of
        order. Never touches a finished request, so it can't undo finalize_request.
        """
        statement = (
            update(requests)
            .where(
                requests.c.request_id == input.request_id,
                requests.c.status.in_(NOT_FINISHED),
            )
            .values(
                files_completed=func.greatest(
                    requests.c.files_completed, input.files_completed
                ),
                files_failed=func.greatest(requests.c.files_failed, input.files_failed),
                total_events=func.greatest(
                    func.coalesce(requests.c.total_events, 0), input.total_events
                ),
                total_bytes=func.greatest(
                    func.coalesce(requests.c.total_bytes, 0), input.total_bytes
                ),
            )
        )
        async with self.engine.begin() as conn:
            await conn.execute(statement)

    @activity.defn
    async def finalize_request(self, input: FinalizeInput) -> None:
        """Record how the request ended, once.

        Only a request that hasn't finished is updated: a retry finds it finished
        and leaves finish_time as first written, and a request the app already
        ended (canceled) keeps the app's record.

        A bad dataset's message is replaced by the DID finder's own, read from the
        dataset row in the same statement.
        """
        values = dict(
            status=input.status,
            finish_time=utc_now(),
            files_completed=input.files_completed,
            files_failed=input.files_failed,
            total_events=input.total_events,
            total_bytes=input.total_bytes,
        )
        if input.message is not None:
            values["failure_description"] = (
                func.coalesce(_lookup_error(), input.message)
                if input.status == REQUEST_BAD_DATASET
                else input.message
            )
        statement = (
            update(requests)
            .where(
                requests.c.request_id == input.request_id,
                requests.c.status.in_(NOT_FINISHED),
            )
            .values(**values)
            .returning(requests.c.failure_description)
        )
        async with self.engine.begin() as conn:
            row = (await conn.execute(statement)).one_or_none()
        if row is not None:
            activity.logger.info(
                "Request %s %s: %d files completed, %d failed%s",
                input.request_id,
                input.status,
                input.files_completed,
                input.files_failed,
                f" ({row.failure_description})" if row.failure_description else "",
            )
        else:
            activity.logger.info(
                "Request %s not finalized as %s: missing, or already finished",
                input.request_id,
                input.status,
            )

    def all(self) -> list:
        return [
            self.record_request_workflow,
            self.mark_request_running,
            self.record_request_progress,
            self.finalize_request,
        ]
