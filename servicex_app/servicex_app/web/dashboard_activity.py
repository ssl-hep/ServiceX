"""Dashboard aggregates scoped to the same requests as the unfiltered table."""

from collections import Counter
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import String, and_, case, cast, extract, func, select

from servicex_app.models import (
    DatasetFile as File,
    LogMessage as Log,
    TransformationResult as Result,
    TransformRequest as Job,
    TransformStatus as Status,
    db,
)
from .file_activity import SAMPLE, describe, latest_activity

# These are requested replica domains, not proof of a particular network route.
SITES = {
    "bnl.gov": "BNL",
    "cern.ch": "CERN",
    "desy.de": "DESY",
    "uchicago.edu": "UChicago",
    "fnal.gov": "Fermilab",
    "rl.ac.uk": "RAL",
    "in2p3.fr": "IN2P3",
    "triumf.ca": "TRIUMF",
    "nikhef.nl": "Nikhef",
}


def site_name(path):
    host = describe(path if isinstance(path, str) else "")[1]
    if not host:
        return "Unknown"
    for domain, site in SITES.items():
        if host == domain or host.endswith("." + domain):
            return site
    return "Other"


def history(visible, now):
    # Include samples from requests that finished inside the window. Missing
    # observations must remain distinct from observed idle connections.
    end = int(now.timestamp()) // 10
    start = end - 89
    epoch = extract("epoch", Log.timestamp)
    # PostgreSQL rounds fractional seconds on integer casts.
    if db.engine.dialect.name == "postgresql":
        epoch = func.floor(epoch)
    bucket = cast(epoch, db.BigInteger).op("/")(10)
    samples = (
        select(bucket, func.sum(Log.extra["rx_bps"].as_float()))
        .where(
            Log.request_id.in_(visible),
            Log.component == "transformer_sidecar",
            Log.message == SAMPLE,
            Log.timestamp >= datetime.fromtimestamp(start * 10, timezone.utc),
            Log.timestamp <= now,
        )
        .group_by(bucket)
    )
    values = dict(db.session.execute(samples).all())
    return [values.get(i) for i in range(start, end + 1)]


def overview(query, group, value):
    now = datetime.now(timezone.utc)
    statuses = {
        state.string_name: count
        for state, count in query.with_entities(Job.status, func.count()).group_by(
            Job.status
        )
    }
    visible = query.with_entities(Job.request_id).statement
    running = (
        query.filter(Job.status == Status.running)
        .with_entities(Job.request_id)
        .statement
    )
    latest, _, _ = latest_activity(running, now, include_source=True)
    stage = case(
        (Result.transform_status == "success", "done"),
        (Result.id.isnot(None), "failed"),
        else_=func.coalesce(latest.c.phase, "discovered"),
    )
    source = case((stage == "transfer", latest.c.source))
    rate = Log.extra["rx_bps"].as_float()
    rows = (
        select(
            Job.request_id,
            stage,
            source,
            func.count(),
            func.sum(case((stage == "transfer", rate))),
            func.count(
                case(
                    (
                        and_(
                            Log.message == SAMPLE,
                            latest.c.stamp > now - timedelta(seconds=30),
                            Result.id.is_(None),
                        ),
                        rate,
                    )
                )
            ),
        )
        .select_from(Job)
        .join(File, File.dataset_id == Job.did_id)
        .outerjoin(
            latest,
            and_(
                latest.c.request_id == Job.request_id,
                latest.c.fid == cast(File.id, String),
            ),
        )
        .outerjoin(Log, Log.id == latest.c.event)
        .outerjoin(
            Result, and_(Result.file_id == File.id, Result.request_id == Job.request_id)
        )
        .where(Job.request_id.in_(running))
        .group_by(Job.request_id, stage, source)
    )
    files, sites = Counter(), Counter()
    matches = set()
    speed = measured = 0
    for rid, phase, path, count, total, samples in db.session.execute(rows):
        files[phase] += count
        measured += samples
        if group == "file" and phase == value:
            matches.add(rid)
        if phase == "transfer":
            site = site_name(path)
            sites[site] += count
            speed += total or 0
            if group == "site" and site == value:
                matches.add(rid)
    pod = Log.extra["place"]["pod"].as_string()
    workers = db.session.scalar(
        select(func.count(func.distinct(pod))).where(
            Log.request_id.in_(running),
            Log.component == "transformer_sidecar",
            Log.timestamp > now - timedelta(seconds=60),
            pod.notin_(["", "unknown"]),
        )
    )
    if group == "status":
        state = next((s for s in Status if s.string_name == value), None)
        query = query.filter(Job.status == state)
    elif group in ("file", "site"):
        query = query.filter(Job.request_id.in_(matches))
    return (
        dict(
            files=files,
            sites=sites,
            statuses=statuses,
            workers=(workers or None) if statuses.get("Running") else 0,
            remaining=sum(files.values()) - files["done"] - files["failed"],
            rate=speed if measured else None,
            history=history(visible, now),
            destination=current_app.config.get("FILE_ACTIVITY_SITE") or "ServiceX",
            enabled=bool(current_app.config.get("TRANSFORMER_VECTOR_ENABLED")),
        ),
        query,
    )
