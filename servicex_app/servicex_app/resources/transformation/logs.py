# Copyright (c) 2026, IRIS-HEP
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.
#
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# * Neither the name of the copyright holder nor the names of its
#   contributors may be used to endorse or promote products derived from
#   this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
from datetime import datetime, timezone

from flask import current_app
from flask_restful import reqparse

from servicex_app.decorators import auth_required
from servicex_app.models import LogMessage, TransformRequest
from servicex_app.resources.servicex_resource import ServiceXResource

MAX_PER_PAGE = 500

parser = reqparse.RequestParser()
parser.add_argument("level", type=str, location="args")
parser.add_argument("component", type=str, location="args")
parser.add_argument("since", type=str, location="args")
parser.add_argument("page", type=int, default=1, location="args")
parser.add_argument("per_page", type=int, default=LogMessage.PAGE_SIZE, location="args")


class TransformationLogs(ServiceXResource):
    @auth_required
    def get(self, request_id):
        transform = TransformRequest.lookup(request_id)
        if not transform:
            msg = f"Transformation request not found with id: {request_id}"
            current_app.logger.error(msg, extra={"request_id": request_id})
            return {"message": msg}, 404

        args = parser.parse_args()

        min_level_no = None
        if args["level"]:
            min_level_no = LogMessage.level_no_for(args["level"])
            if min_level_no is None:
                return {
                    "message": (
                        f"Unknown log level {args['level']}; expected one of "
                        f"{', '.join(LogMessage.LEVELS)}"
                    )
                }, 400

        since = None
        if args["since"]:
            # fromisoformat only accepts a trailing "Z" (Zulu/UTC) from Python
            # 3.11 on; spell it as an offset so older interpreters parse it too.
            since_str = args["since"]
            if since_str[-1:] in ("Z", "z"):
                since_str = since_str[:-1] + "+00:00"
            try:
                since = datetime.fromisoformat(since_str)
            except ValueError:
                return {
                    "message": (
                        f"since value {args['since']} "
                        "is not an ISO 8601 compliant datetime"
                    )
                }, 400
            # The column is timestamptz: read a naive value as UTC, and
            # normalise any offset to UTC so the comparison never depends on
            # the database session's time zone.
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            else:
                since = since.astimezone(timezone.utc)

        page = max(1, args["page"])
        per_page = min(max(1, args["per_page"]), MAX_PER_PAGE)

        logs = LogMessage.for_request(
            transform.request_id,
            min_level_no=min_level_no,
            component=args["component"],
            since=since,
            newest_first=False,
        ).paginate(page=page, per_page=per_page, error_out=False)

        return {
            "request_id": transform.request_id,
            "logs": [msg.to_json() for msg in logs.items],
            "page": logs.page,
            "per_page": logs.per_page,
            "pages": logs.pages,
            "total": logs.total,
            "has_next": logs.has_next,
        }
