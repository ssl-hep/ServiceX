"""Shared filters for dashboard and dataset listings."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import abort, request
from sqlalchemy import or_

DATE_OPTIONS = {
    "today": "Today",
    "yesterday": "Yesterday",
    "week": "Last 7 days",
    "month": "Last 30 days",
    "custom": "Custom range",
    "all": "All dates",
}


def date_window(period, args, zone):
    """Convert inclusive calendar dates to a half-open interval in naive UTC."""
    today = datetime.now(zone).date()
    if period == "all":
        return None
    if period == "custom":
        first = date.fromisoformat(args.get("from", ""))
        last = date.fromisoformat(args.get("to", ""))
        if first > last:
            raise ValueError("Invalid range")
    elif period == "yesterday":
        first = last = today - timedelta(days=1)
    else:
        last = today
        first = today - timedelta(days={"today": 0, "week": 6, "month": 29}[period])

    def midnight(day):
        return (
            datetime.combine(day, time.min, zone)
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
        )

    return midnight(first), midnight(last + timedelta(days=1))


def filter_dates(query, column):
    args = request.args
    period = args.get("date", "today")
    if period not in DATE_OPTIONS:
        abort(400, "Unknown date filter")
    try:
        zone = ZoneInfo(
            request.headers.get("X-ServiceX-Timezone") or args.get("tz") or "UTC"
        )
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc
    try:
        window = date_window(period, args, zone)
    except (ValueError, OverflowError):
        abort(400, "Choose a valid start and end date")
    if window:
        query = query.filter(
            column >= window[0],
            column < window[1],
        )
    return query


def search_records(query, identifier, *fields):
    term = request.args.get("q", "").strip()
    if not term:
        return query
    matches = [field.icontains(term, autoescape=True) for field in fields]
    if term.isdecimal() and len(term) <= 10 and int(term) <= 2147483647:
        matches.append(identifier == int(term))
    return query.filter(or_(*matches))
