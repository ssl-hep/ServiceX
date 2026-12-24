from flask import render_template, abort, current_app, request

from servicex_app.decorators import oauth_required
from servicex_app.models import TransformRequest, LogMessage


@oauth_required
def transformation_request(id_: str):
    current_app.logger.debug(f"Got transformation request: {id_}")
    req = TransformRequest.lookup(id_)
    if not req:
        abort(404)

    page = request.args.get("page", 1, type=int)
    log_level = request.args.get("log_level", "").upper()
    # The filter is a minimum severity: this level and everything above it.
    # An unrecognized level is no filter at all, not an empty result.
    min_level = LogMessage.level_no_for(log_level)

    logs = LogMessage.for_request(req.request_id, min_level_no=min_level).paginate(
        page=page, per_page=LogMessage.PAGE_SIZE, error_out=False
    )

    return render_template(
        "transformation_request.html",
        req=req,
        logs=logs,
        log_levels=LogMessage.LEVELS,
        active_level=log_level if min_level is not None else None,
    )
