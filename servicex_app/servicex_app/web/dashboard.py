import itertools
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import abort, jsonify, render_template, request, session
from flask_restful import reqparse
from sqlalchemy import or_

from servicex_app.models import TransformRequest, TransformStatus
from .dashboard_activity import overview

model_attributes = {
    "start": TransformRequest.submit_time,
    "finish": TransformRequest.finish_time,
    "status": TransformRequest.status,
}
parser = reqparse.RequestParser()
parser.add_argument("page", default=1, type=int, location="args")
sort_choices = tuple(model_attributes.keys())
parser.add_argument(
    "sort",
    choices=sort_choices,
    default="start",
    location="args",
    help=f"Sort must be one of: {', '.join(map(repr, sort_choices))}.",
)
order_choices = ("asc", "desc")
parser.add_argument(
    "order",
    choices=order_choices,
    default="desc",
    location="args",
    help="Order must be 'asc' or 'desc'.",
)


DATE_OPTIONS = {
    "today": "Today",
    "yesterday": "Yesterday",
    "week": "Last 7 days",
    "month": "Last 30 days",
    "custom": "Custom range",
    "all": "All dates",
}


def submission_window(period, args, zone):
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


def filter_requests(query):
    args = request.args
    period = args.get("date", "today")
    if period not in DATE_OPTIONS:
        abort(400, "Unknown submission date filter")
    try:
        zone = ZoneInfo(request.headers.get("X-ServiceX-Timezone", "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc
    try:
        window = submission_window(period, args, zone)
    except (ValueError, OverflowError):
        abort(400, "Choose a valid start and end date")
    if window:
        query = query.filter(
            model_attributes["start"] >= window[0],
            model_attributes["start"] < window[1],
        )
    term = args.get("q", "").strip()
    if term:
        fields = [
            TransformRequest.title,
            TransformRequest.did,
            TransformRequest.request_id,
        ]
        matches = [field.icontains(term, autoescape=True) for field in fields]
        if term.isdecimal() and len(term) <= 10 and int(term) <= 2147483647:
            matches.append(TransformRequest.id == int(term))
        query = query.filter(or_(*matches))
    if args.get("status") and args.get("group") != "status":
        status = TransformStatus.__members__.get(args["status"])
        if status is None:
            abort(400, "Unknown transform status")
        query = query.filter(TransformRequest.status == status)
    if args.get("failed") == "1":
        query = query.filter(TransformRequest.files_failed > 0)
    return query


def dashboard(template_name: str, user_specific=False):
    args = parser.parse_args()
    sort, order = args["sort"], args["order"]
    query = TransformRequest.query.filter_by()

    if user_specific:
        query = query.filter_by(submitted_by=session["user_id"])

    group = request.args.get("group", "")
    value = request.args.get("value", "")
    refresh = request.headers.get("X-ServiceX-Overview") == "1"
    if refresh or group:
        data, query = overview(query, group, value)
    # Keep the overview and Cancel All scoped to all authorized requests.
    query = filter_requests(query)
    sort_column = model_attributes[sort]
    sort_order = sort_column.asc() if order == "asc" else sort_column.desc()
    pagination = query.order_by(sort_order, TransformRequest.id.desc()).paginate(
        page=args["page"], per_page=15, error_out=False
    )
    if refresh:
        response = jsonify(
            **data, table=render_template("dashboard_rows.html", pagination=pagination)
        )
        response.cache_control.no_store = True
        response.vary.add("X-ServiceX-Overview")
        return response
    return render_template(
        template_name,
        pagination=pagination,
        dropdown_options=list(itertools.product(sort_choices, order_choices)),
        date_options=DATE_OPTIONS,
        statuses=TransformStatus,
        active_sort=sort,
        active_order=order,
    )
