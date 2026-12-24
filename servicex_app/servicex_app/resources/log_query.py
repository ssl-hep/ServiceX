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
"""
Query parameters and response shape shared by the REST log endpoints:
/servicex/transformation/<request_id>/logs and /servicex/datasets/<id>/logs.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from flask_restful import reqparse

from servicex_app.models import LogMessage

MAX_PER_PAGE = 500

_parser = reqparse.RequestParser()
_parser.add_argument("level", type=str, location="args")
_parser.add_argument("component", type=str, location="args")
_parser.add_argument("since", type=str, location="args")
_parser.add_argument("page", type=int, default=1, location="args")
_parser.add_argument(
    "per_page", type=int, default=LogMessage.PAGE_SIZE, location="args"
)


class InvalidLogQuery(ValueError):
    """A log query parameter that cannot be honoured; the message says why."""


def _parse_since(value: str) -> datetime:
    # fromisoformat only accepts a trailing "Z" (Zulu/UTC) from Python 3.11
    # on; spell it as an offset so older interpreters parse it too.
    since_str = value[:-1] + "+00:00" if value[-1:] in ("Z", "z") else value
    try:
        since = datetime.fromisoformat(since_str)
    except ValueError:
        raise InvalidLogQuery(
            f"since value {value} is not an ISO 8601 compliant datetime"
        )
    # The column is timestamptz: read a naive value as UTC, and normalise any
    # offset to UTC so the comparison never depends on the database session's
    # time zone.
    if since.tzinfo is None:
        return since.replace(tzinfo=timezone.utc)
    return since.astimezone(timezone.utc)


@dataclass(frozen=True)
class LogQuery:
    """The filters and page a client asked for, validated."""

    min_level_no: Optional[int]
    component: Optional[str]
    since: Optional[datetime]
    page: int
    per_page: int

    @classmethod
    def from_request(cls) -> "LogQuery":
        """
        Read the current request's query string. Raises InvalidLogQuery for an
        unknown level or an unparseable since; out of range page and per_page
        values are clamped rather than refused.
        """
        args = _parser.parse_args()

        min_level_no = None
        if args["level"]:
            min_level_no = LogMessage.level_no_for(args["level"])
            if min_level_no is None:
                raise InvalidLogQuery(
                    f"Unknown log level {args['level']}; expected one of "
                    f"{', '.join(LogMessage.LEVELS)}"
                )

        return cls(
            min_level_no=min_level_no,
            component=args["component"] or None,
            since=_parse_since(args["since"]) if args["since"] else None,
            page=max(1, args["page"]),
            per_page=min(max(1, args["per_page"]), MAX_PER_PAGE),
        )

    @property
    def filters(self) -> dict:
        """
        Keyword arguments for LogMessage.for_request and for_dataset. Records
        come back oldest first, so a client tails the log by passing the last
        record's timestamp as the next since.
        """
        return {
            "min_level_no": self.min_level_no,
            "component": self.component,
            "since": self.since,
            "newest_first": False,
        }

    def page_of(self, query) -> dict:
        """One page of `query` as the endpoints' JSON body, minus the owner id."""
        logs = query.paginate(page=self.page, per_page=self.per_page, error_out=False)
        return {
            "logs": [msg.to_json() for msg in logs.items],
            "page": logs.page,
            "per_page": logs.per_page,
            "pages": logs.pages,
            "total": logs.total,
            "has_next": logs.has_next,
        }
