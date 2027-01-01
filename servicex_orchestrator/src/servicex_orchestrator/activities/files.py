"""The activities that hand a request its files and record what became of each.

`files` is the app's (the DID finders PUT them to it), so it is only read here;
`transform_result` is the orchestrator's entirely. Each activity is idempotent (see
the README, "Rules for DB activities").
"""

from typing import Optional

from sqlalchemy import Row, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from temporalio import activity

from servicex_orchestrator.activities.datasets import utc_now
from servicex_orchestrator.activities.request_status import NOT_FINISHED
from servicex_orchestrator.db.tables import files, requests, transform_result
from servicex_orchestrator.models import (
    FILE_FAILURE,
    FILE_SUCCESS,
    ClaimBatchInput,
    FileRef,
    FileResult,
    RecordFileResultInput,
)

# transform_result.file_path is a varchar(512)
FILE_PATH_LENGTH = 512


def replicas_of(paths: str) -> list[str]:
    """The app stores a file's replicas comma-joined, in the DID finder's order."""
    return [p.strip() for p in paths.split(",") if p.strip()]


def file_key_of(file_id: int, file_key: Optional[str], replicas: list[str]) -> str:
    """A NULL file_key is a duplicate row from before the v1_10_0 migration, which
    backfilled each file's key from its first replica and left the duplicates NULL.
    Falling back to the same rule gives the duplicate its sibling's key, so both
    write the same output object rather than two copies of it."""
    if file_key is not None:
        return file_key
    fallback = replicas[0] if replicas else f"file-id:{file_id}"
    activity.logger.warning(
        "File %s has no file_key (a pre-migration duplicate); using %s",
        file_id,
        fallback,
    )
    return fallback


def counted(
    status: Optional[str], events: Optional[int], size: Optional[int]
) -> tuple[int, int, int, int]:
    """What one transform_result row adds to its request's (files_completed,
    files_failed, total_events, total_bytes): the same rule FileBatchWorkflow uses
    for its batch totals, so the two agree."""
    if status == FILE_SUCCESS:
        return (1, 0, events or 0, size or 0)
    if status == FILE_FAILURE:
        return (0, 1, 0, 0)
    return (0, 0, 0, 0)


class FileActivities:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    @activity.defn
    async def claim_file_batch(self, input: ClaimBatchInput) -> list[FileRef]:
        """The dataset's next files past the request's cursor, up to the high-water
        mark.

        Not a claim in the DB: the workflow's cursor is what makes each file go to
        one batch. Files at or below the high-water mark are committed (the lookup
        signals only ids it has written), so reading the same range again returns
        the same ids.
        """
        statement = (
            select(files.c.id, files.c.file_key, files.c.paths)
            .where(
                files.c.dataset_id == input.dataset_id,
                files.c.id > input.after,
                files.c.id <= input.up_to,
            )
            .order_by(files.c.id)
            .limit(input.limit)
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(statement)).all()
        batch = []
        for row in rows:
            replicas = replicas_of(row.paths)
            batch.append(
                FileRef(
                    file_id=row.id,
                    file_key=file_key_of(row.id, row.file_key, replicas),
                    replicas=replicas,
                )
            )
        activity.logger.info(
            "Request %s: %d files of dataset %s with %d < id <= %d (limit %d)",
            input.request_id,
            len(batch),
            input.dataset_id,
            input.after,
            input.up_to,
            input.limit,
            extra={"request_id": input.request_id},
        )
        return batch

    @activity.defn
    async def record_file_result(self, input: RecordFileResultInput) -> None:
        """Upsert the file's transform_result row (the file's path, status, timing,
        sizes and output object name), and move the request's counters by what that
        changed, so the UI's progress moves a file at a time.

        The counters move by the difference between the row before and after, so a
        retry, which finds its own row already written, changes nothing. The request
        row is locked first: every result for the request waits on that lock, so the
        row read before the upsert is never stale. A finished request's counters are
        left alone: finalize_request wrote them. The request workflow still writes
        absolute totals after each batch and at the end (record_request_progress,
        finalize_request), which agree with these.
        """
        r = input.result
        if r.replica_used:
            file_path = r.replica_used[:FILE_PATH_LENGTH]
        else:
            # A file that failed for good never reports a replica: show its first.
            file_path = func.coalesce(
                select(
                    func.left(func.split_part(files.c.paths, ",", 1), FILE_PATH_LENGTH)
                )
                .where(files.c.id == r.file_id)
                .scalar_subquery(),
                "",
            )
        seconds = max(r.transform_seconds, 0.0)
        values = {
            "file_id": r.file_id,
            "request_id": input.request_id,
            "file_path": file_path,
            "transform_status": r.status,
            "transform_time": round(seconds),
            "total_events": r.events,
            "total_bytes": r.bytes,
            "avg_rate": r.events / seconds if seconds > 0 else 0.0,
            "s3_object_name": r.object_name,
        }
        upsert = pg_insert(transform_result).values(created_at=utc_now(), **values)
        # created_at stays as first written: the results API pages on it.
        upsert = upsert.on_conflict_do_update(
            index_elements=[transform_result.c.file_id, transform_result.c.request_id],
            set_={name: upsert.excluded[name] for name in values},
        )
        lock = (
            select(requests.c.status)
            .where(requests.c.request_id == input.request_id)
            .with_for_update()
        )
        previous = select(
            transform_result.c.transform_status,
            transform_result.c.total_events,
            transform_result.c.total_bytes,
        ).where(
            transform_result.c.file_id == r.file_id,
            transform_result.c.request_id == input.request_id,
        )
        # Reads the old row and writes the new one in one round trip, since results
        # queue on the lock meanwhile: a query doesn't see what its own CTEs write.
        replace = previous.add_cte(upsert.cte("written"))
        async with self.engine.begin() as conn:
            request_status = (await conn.execute(lock)).scalar_one_or_none()
            before = (await conn.execute(replace)).one_or_none()
            if request_status in NOT_FINISHED:
                await self._count(conn, input.request_id, before, r)

        extra = {"request_id": input.request_id, "file_id": r.file_id}
        if r.status == FILE_SUCCESS:
            activity.logger.info(
                "File %s transformed to %s", r.file_id, r.object_name, extra=extra
            )
        else:
            # transform_result has no column for why; the request's log records do.
            activity.logger.error(
                "File %s failed (%s): %s",
                r.file_id,
                r.error_type,
                r.error_message,
                extra=extra,
            )

    @staticmethod
    async def _count(
        conn: AsyncConnection, request_id: str, before: Optional[Row], r: FileResult
    ) -> None:
        """Add the change from the file's old row (if any) to its new one."""
        old = counted(*before) if before else (0, 0, 0, 0)
        new = counted(r.status, r.events, r.bytes)
        completed, failed, events, size = (n - o for n, o in zip(new, old))
        if not (completed or failed or events or size):
            return
        await conn.execute(
            update(requests)
            .where(requests.c.request_id == request_id)
            .values(
                files_completed=requests.c.files_completed + completed,
                files_failed=requests.c.files_failed + failed,
                total_events=func.coalesce(requests.c.total_events, 0) + events,
                total_bytes=func.coalesce(requests.c.total_bytes, 0) + size,
            )
        )

    def all(self) -> list:
        return [self.claim_file_batch, self.record_file_result]
