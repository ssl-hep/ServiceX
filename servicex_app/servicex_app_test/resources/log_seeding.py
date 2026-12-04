"""Seed LogMessage rows for the REST log endpoint tests."""

from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

from servicex_app.models import LogMessage, db

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
ALL_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def seed_logs(
    client,
    levels: Sequence[str],
    components: Optional[Sequence[str]] = None,
    *,
    request_id: Optional[str] = None,
    dataset_id: Optional[int] = None,
):
    """
    Insert one LogMessage row per entry in `levels`, owned by `request_id`
    (a transform's records) or `dataset_id` (a DID finder's records).

    Pass exactly one owner, the way the Vector aggregator writes them: a real
    record is keyed by one or the other and the unused column is null.

    Record i is shaped so tests can assert on it without reading it back:
      - id is "<owner>-<i:03d>", where owner is the request id or
        "dataset-<dataset_id>". The zero padding keeps string order the same
        as insertion order, matching the id tiebreaker in LogMessage's
        queries, and the owner prefix keeps ids unique when a test seeds
        several owners.
      - timestamp is BASE_TIME + i seconds, so insertion order is time
        order, and a `since` of BASE_TIME + n seconds keeps records n+1
        onward.
      - level_no is derived from the level name, the same way the Vector
        aggregator does it, so the `level` filter runs against real values.
        An unknown name gets 0.
      - message is "message <i>", so tests can check which records came
        back and in what order.
      - extra is {"n": i}, to check that the JSON column round-trips.
      - logger is always "servicex.transformer".

    `components`, when given, sets each record's component, one entry per
    level. Without it every record's component is "transformer".

    Timestamps are timezone-aware UTC, to match the timestamptz column.
    SQLite stores them without an offset, which is why the endpoints
    convert `since` to UTC before comparing.

    The rows are committed in their own app context, so they are visible
    to the requests the test client makes afterwards.
    """
    assert (request_id is None) != (dataset_id is None), "pass exactly one owner"
    owner = request_id if request_id is not None else f"dataset-{dataset_id}"

    with client.application.app_context():
        for i, level in enumerate(levels):
            db.session.add(
                LogMessage(
                    id=f"{owner}-{i:03d}",
                    timestamp=BASE_TIME + timedelta(seconds=i),
                    level=level,
                    level_no=LogMessage.LEVELS.get(level, 0),
                    logger="servicex.transformer",
                    component=components[i] if components else "transformer",
                    message=f"message {i}",
                    extra={"n": i},
                    request_id=request_id,
                    dataset_id=dataset_id,
                )
            )
        db.session.commit()
