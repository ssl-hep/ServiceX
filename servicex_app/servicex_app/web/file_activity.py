"""File activity from the same Vector events and results used by request details."""

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import abort, current_app, jsonify, render_template, request, session
from sqlalchemy import String, and_, case, cast, func, select

from servicex_app.decorators import is_admin_user, oauth_required
from servicex_app.models import (
    DatasetFile as File,
    LogMessage as Log,
    TransformationResult as Result,
    TransformRequest,
    TransformStatus,
    db,
)

ATTEMPT = "trying to transform file"
SAMPLE = "Grid socket sample"
SUBMITTED = "Submitted file for processing."
STAGES = {
    SUBMITTED: "queued",
    "got transform request.": "starting",
    ATTEMPT: "opening",
    "Worker started transformation.": "transform",
    SAMPLE: "transform",
    "Science container completed with status success.": "writing",
    "Science container completed with status failure.": "retry",
    "Worker converting output.": "converting",
    "Uploading file to object store.": "storing",
    "File uploaded to object store.": "saving",
    "Worker recording result.": "saving",
    "File processed.": "saving",
    "Received exception doing transform": "error",
    "Science container not responding. Shutting down this transformer.": "error",
}
PAGE_SIZE = 25
HARD_FAILURE = "Hard Failure: "
STORE_FAILURE = "Error uploading file to object store:"


def failure_reason(message, body):
    """Return only fixed categories. Error text can include signed URLs."""
    if message.startswith(STORE_FAILURE):
        return "storage"
    if message.startswith(HARD_FAILURE + "Sidecar format conversion failed"):
        return "conversion"
    if message.startswith(HARD_FAILURE + "Property naming error:"):
        return "selection"
    # Science logs can include warnings from unrelated connections. Require
    # a remote input error signature, never just a rate, a URL or a timeout.
    for line in (message + "\n" + (body if isinstance(body, str) else "")).splitlines():
        if re.search(
            r"(?:TNetXNGFile::(?:Open|ReadBuffer)|XRootD|XrdCl|roots?://)", line, re.I
        ):
            if re.search(
                r"(?:permission denied|not authorized|access denied)", line, re.I
            ):
                return "access"
            if re.search(r"(?:no such file|file not found)", line, re.I):
                return "missing"
            if re.search(
                r"(?:timed? ?out|connection (?:reset|refused)|operation expired|"
                r"read error|failed to (?:open|read)|unable to open)",
                line,
                re.I,
            ):
                return "input"
    return "unknown"


def describe(path):
    # Only expose a basename and hostnames, even for nested XCache URLs.
    try:
        outer = urlsplit(path)
        nested = outer.path.lstrip("/")
        cached = bool(re.match(r"^(?:roots?|https?|davs)://", nested, re.I))
        source = urlsplit(nested) if cached else outer
        return (
            source.path.split("/")[-1],
            source.hostname,
            outer.hostname if cached else None,
        )
    except ValueError:
        return "", None, None


def get_request(key):
    req = TransformRequest.lookup(key)
    if not req or (
        current_app.config.get("ENABLE_AUTH")
        and req.submitted_by != session.get("user_id")
        and not is_admin_user()
    ):
        abort(404)
    return req


@oauth_required
def file_activity(id_):
    return render_template(
        "file_activity.html", req=get_request(id_), title="File activity"
    )


def latest_activity(request_ids, now, *, include_source=False):
    # Cast IDs to text so malformed log metadata cannot cause an integer
    # conversion failure. Vector may receive the same ID as a number or string.
    key = cast(Log.extra["file_id"].as_string(), String)
    scope = (
        Log.request_id.in_(request_ids),
        (Log.component == "transformer_sidecar")
        | ((Log.component == "servicex_app") & (Log.message == SUBMITTED)),
        Log.timestamp.isnot(None),
    )
    # Only fresh, positive samples are evidence of inbound traffic. Remote
    # input can be streamed throughout the science container's computation.
    phase = case(
        (
            and_(
                Log.message == SAMPLE,
                Log.timestamp > now - timedelta(seconds=30),
                Log.extra["rx_bps"].as_float() > 0,
            ),
            "transfer",
        ),
        else_=case(STAGES, value=Log.message),
    )
    partition = (Log.request_id, key)
    columns = []
    if include_source:
        # An attempt carries the requested URI. Socket samples only carry rates.
        columns.append(
            func.first_value(
                case((Log.message == ATTEMPT, Log.extra["input_path"].as_string()))
            )
            .over(
                partition_by=partition,
                order_by=(
                    (Log.message == ATTEMPT).desc(),
                    Log.timestamp.desc(),
                    Log.id.desc(),
                ),
            )
            .label("source")
        )
    ranked = (
        select(
            *columns,
            Log.request_id,
            key.label("fid"),
            Log.id.label("event"),
            Log.timestamp.label("stamp"),
            phase.label("phase"),
            func.row_number()
            .over(
                partition_by=partition,
                order_by=(
                    (Log.message == SUBMITTED).asc(),
                    Log.timestamp.desc(),
                    case(
                        {name: i for i, name in enumerate(STAGES)}, value=Log.message
                    ).desc(),
                    Log.id.desc(),
                ),
            )
            .label("position"),
        )
        .where(*scope, Log.message.in_(STAGES))
        .subquery()
    )
    # On fresh SQLite databases the planner can rescan every historical
    # event for each file. Materialize just the last event per file first.
    latest = (
        select(ranked)
        .where(ranked.c.position == 1)
        .cte("latest")
        .prefix_with("MATERIALIZED", dialect="sqlite")
    )
    return latest, scope, key


def snapshot(req):
    now = datetime.now(timezone.utc)
    latest, scope, key = latest_activity([req.request_id], now)
    # A dataset can be shared by requests. Pending requests have not
    # published those files to their workers yet.
    lookup = {
        "looking": "active",
        "created": "pending",
        "complete": "complete",
    }.get(req.dataset.lookup_status.value, "failed")
    if req.status in (TransformStatus.submitted, TransformStatus.pending_lookup):
        fallback = "lookup"
    else:
        fallback = "discovered"
    stage = case(
        (Result.transform_status == "success", "done"),
        (Result.id.isnot(None), "failed"),
        else_=(
            "stopped"
            if req.status.is_complete
            else func.coalesce(latest.c.phase, fallback)
        ),
    )
    files = (
        select(File.id, latest.c.event, latest.c.stamp, stage.label("stage"))
        .outerjoin(latest, latest.c.fid == cast(File.id, String))
        .outerjoin(
            Result, and_(Result.file_id == File.id, Result.request_id == req.request_id)
        )
        .where(File.dataset_id == req.did_id)
        .subquery()
    )
    counts = dict(
        db.session.execute(
            select(files.c.stage, func.count()).group_by(files.c.stage)
        ).all()
    )
    site = current_app.config.get("FILE_ACTIVITY_SITE") or "ServiceX"
    overview = dict(
        status=req.status.string_name,
        finished=req.status.is_complete,
        counts=counts,
        lookup=lookup,
        site=site,
    )
    if request.args.get("summary") == "1":
        return dict(
            **overview,
            files=req.files,
            remaining=req.files_remaining,
            succeeded=req.files_completed,
            failed=req.files_failed,
        )
    chosen = request.args.get("stage", "")
    total = counts.get(chosen, 0) if chosen else sum(counts.values())
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(pages, request.args.get("page", 1, type=int)))
    query = (
        select(files, File.paths, Log.extra, Result.created_at, Result.file_path)
        .join(File, File.id == files.c.id)
        .outerjoin(Log, Log.id == files.c.event)
        .outerjoin(
            Result,
            and_(Result.file_id == files.c.id, Result.request_id == req.request_id),
        )
    )
    if chosen:
        query = query.where(files.c.stage == chosen)
    inactive = ("lookup", "queued", "discovered", "done", "failed", "stopped")
    rows = db.session.execute(
        query.order_by(
            files.c.stage.in_(inactive), files.c.stamp.desc().nullslast(), File.id
        )
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    ).all()
    # Quick transitions (e.g. conversion and storage) can begin and end
    # between polls. Keep a compact trace of observed steps for this page.
    attempts, steps, reasons, attempt_details = {}, {}, {}, {}
    if rows:
        events = (
            select(
                key,
                Log.message,
                Log.extra["input_path"].as_string(),
                Log.extra["rx_bps"].as_float(),
                case(
                    (
                        Log.message.startswith(HARD_FAILURE),
                        Log.extra["log_body"].as_string(),
                    )
                ),
            )
            .where(
                *scope,
                Log.message.in_(STAGES)
                | Log.message.startswith(HARD_FAILURE)
                | Log.message.startswith(STORE_FAILURE),
                key.in_([str(row.id) for row in rows]),
            )
            .order_by((Log.message == SUBMITTED).desc(), Log.timestamp, Log.id)
        )
        for fid, message, path, rate, body in db.session.execute(events):
            records = attempt_details.setdefault(fid, [])
            if message not in STAGES:
                reasons[fid] = failure_reason(message, body)
                continue
            if message == ATTEMPT and isinstance(path, str):
                reasons.pop(fid, None)
                replica = describe(path)
                attempts.setdefault(fid, []).append(replica)
                records.append(
                    dict(host=replica[1], cache=replica[2], traffic=False, outcome=None)
                )
            step = STAGES[message]
            if message == SAMPLE and isinstance(rate, (int, float)) and rate > 0:
                step = "transfer"
            if records:
                if step == "transfer":
                    records[-1]["traffic"] = True
                elif step in ("retry", "writing", "error"):
                    records[-1]["outcome"] = step
            trace = steps.setdefault(fid, [])
            if not trace or trace[-1] != step:
                trace.append(step)

    items = []
    for row in rows:
        history = attempts.get(str(row.id), [])
        name, host, cache = history[-1] if history else describe(row.file_path or "")
        stamp = row.created_at or row.stamp
        if stamp and not stamp.tzinfo:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = max(0, int((now - stamp).total_seconds())) if stamp else None
        extra = row.extra or {}
        place = extra.get("place")
        worker_site = place.get("site") if isinstance(place, dict) else None
        rate = (
            extra.get("rx_bps")
            if row.stage in ("transfer", "transform") and age < 30
            else None
        )
        items.append(
            dict(
                id=row.id,
                name=name or describe(row.paths.split(",")[0])[0] or f"File {row.id}",
                host=host,
                cache=cache,
                site=worker_site if worker_site and worker_site != "unknown" else None,
                steps=steps.get(str(row.id), []),
                attempts=[h or "Local / unknown" for _, h, _ in history],
                replica_history=attempt_details.get(str(row.id), []),
                failure=(
                    reasons.get(str(row.id), "unknown")
                    if row.stage == "failed"
                    else None
                ),
                age=age,
                stage=row.stage,
                rate=rate if isinstance(rate, int) and rate >= 0 else None,
                port=extra.get("port") if rate is not None else None,
            )
        )
    return dict(
        **overview,
        files=items,
        page=page,
        pages=pages,
        total=total,
    )


@oauth_required
def file_activity_data(id_):
    response = jsonify(snapshot(get_request(id_)))
    response.headers["Cache-Control"] = "private, no-store"
    return response
