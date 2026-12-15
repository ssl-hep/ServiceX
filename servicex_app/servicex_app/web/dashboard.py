import itertools

from flask import jsonify, render_template, request, session
from flask_restful import reqparse
from servicex_app.models import TransformRequest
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
        active_sort=sort,
        active_order=order,
    )
