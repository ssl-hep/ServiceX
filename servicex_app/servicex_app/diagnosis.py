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
"""The diagnosis of a failed request: who may see it, and what the agent is told.

See section 8 of docs/development/temporal-migration-plan.md. The API is in
resources/transformation/diagnosis.py.
"""

import json
import math
import re
from datetime import datetime, timedelta
from functools import wraps
from typing import Callable, Optional

from flask import current_app, make_response, request, session, url_for
from flask_jwt_extended import get_jwt_identity
from flask_wtf.csrf import validate_csrf
from sqlalchemy import text
from wtforms import ValidationError

from servicex_app.models import (
    DiagnosisStart,
    LogMessage,
    TransformRequest,
    UserModel,
    db,
)

MAX_MESSAGE_CHARS = 4_000

# What the agent is told about the failure has to fit in a Temporal payload (2 MiB) along
# with the chat so far.
MAX_SELECTION_CHARS = 20_000
MAX_LOG_LINES = 100
MAX_LOG_LINE_CHARS = 2_000
MAX_LOG_BYTES = 500_000

STARTS_WINDOW = timedelta(hours=1)
# Any number that nothing else uses for a Postgres advisory lock with two keys
_STARTS_LOCK = 20_814


def agent_enabled() -> bool:
    return bool(current_app.config.get("AGENT_ENABLED"))


def requesting_user() -> Optional[UserModel]:
    """The user behind this request, signed in to the site or with an API token.

    Read from the database: a session outlives a deleted account and a lost admin role.
    Only for routes that already require one of the two, with auth enabled.
    """
    if session.get("is_authenticated"):
        user_id = session.get("user_id")
        return UserModel.find_by_id(user_id) if user_id else None
    return UserModel.find_by_email(get_jwt_identity())


def can_see_diagnosis(transform: TransformRequest) -> bool:
    """Whether the diagnosis and its chat may be shown to whoever asks.

    Every signed-in user can open any request's page. The chat is only for the user who
    submitted the request, and for admins. False when the agent is off.
    """
    if not agent_enabled():
        return False
    if not current_app.config.get("ENABLE_AUTH"):
        return True
    user = requesting_user()
    if user is None or user.pending:
        return False
    return bool(user.admin) or transform.submitted_by == user.id


def visible_badge(transform: TransformRequest) -> Optional[str]:
    """The state for the requests table and the status endpoint. None if there is nothing
    to show, or if it isn't for whoever asks."""
    state = transform.diagnosis_badge if agent_enabled() else None
    return state if state and can_see_diagnosis(transform) else None


def csrf_protected(fn: Callable) -> Callable:
    """Refuse a request that another site may have made the user's browser send.

    The page sends the token from its `csrf-token` meta tag in the X-CSRFToken header.
    API clients don't need one: no browser adds their bearer token by itself. Goes under
    @auth_required, which lets a request without a session through only with such a token.
    """

    @wraps(fn)
    def inner(*args, **kwargs):
        if current_app.config.get("ENABLE_AUTH") and not session.get(
            "is_authenticated"
        ):
            return fn(*args, **kwargs)
        try:
            validate_csrf(
                request.headers.get("X-CSRFToken"),
                # As long as the session it belongs to: the page may stay open for hours
                time_limit=int(current_app.permanent_session_lifetime.total_seconds()),
            )
        except ValidationError as err:
            return make_response(
                {"message": f"{err} Reload the page and try again."}, 403
            )
        return fn(*args, **kwargs)

    return inner


class TooManyStarts(Exception):
    """The user has used up the diagnoses and retries of this hour."""

    def __init__(self, limit: int, seconds: float):
        self.seconds = max(math.ceil(seconds), 1)
        minutes = math.ceil(self.seconds / 60)
        wait = "a minute" if minutes == 1 else f"{minutes} minutes"
        what = (
            f"{limit} diagnoses and retries" if limit > 1 else "one diagnosis or retry"
        )
        if current_app.config.get("ENABLE_AUTH"):
            reason = f"You can start {what} per hour, and you have used them up."
        else:
            reason = f"This ServiceX allows {what} per hour for all users together."
        super().__init__(f"{reason} Please try again in {wait}.")


def count_start() -> DiagnosisStart:
    """Count a diagnosis or a retry against the hourly limit of whoever asks for it.

    Part of the caller's transaction, after it has the diagnosis' row: always in that
    order, so that two of them can't wait for each other. Raises TooManyStarts.
    """
    limit = current_app.config.get("AGENT_DIAGNOSES_PER_USER_PER_HOUR", 20)
    user = requesting_user() if current_app.config.get("ENABLE_AUTH") else None
    user_id = user.id if user else None
    if db.engine.dialect.name == "postgresql":
        # Whoever asks at the same time waits here, and then counts this one, too.
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(:lock, :user)"),
            {"lock": _STARTS_LOCK, "user": user_id or 0},
        )
    now = datetime.utcnow()
    mine = DiagnosisStart.query.filter(DiagnosisStart.user_id == user_id)
    mine.filter(DiagnosisStart.started_at <= now - STARTS_WINDOW).delete(
        synchronize_session=False
    )
    starts = mine.order_by(DiagnosisStart.started_at).all()
    if len(starts) >= limit:
        free_at = starts[-limit].started_at + STARTS_WINDOW
        raise TooManyStarts(limit, (free_at - now).total_seconds())
    start = DiagnosisStart(user_id=user_id, started_at=now)
    db.session.add(start)
    return start


def chat_limit(turn: int) -> Optional[str]:
    """Why the chat takes no more messages. Each one is a turn after turn 0."""
    limit = current_app.config.get("AGENT_MESSAGES_PER_DIAGNOSIS", 30)
    if turn < limit:
        return None
    messages = "one message" if limit == 1 else f"{limit} messages"
    return f"This chat has reached its limit of {messages}."


# A dataset's name with its scope, or an official one without it. `*` only finds patterns,
# to leave them out.
_NAME = re.compile(
    r"(?<![\w.:*/-])[A-Za-z][\w.-]*:[\w*][\w.*-]*|(?<![\w.:*-])[A-Za-z]\w*(?:\.[\w*-]+){3,}"
)

_GATEWAY_PROBLEMS = {
    "GatewayBusy": "is busy",
    "GatewayDenied": "refused this ServiceX",
    "GatewayTimeout": "took too long",
}


def names_in(text: str) -> list[str]:
    """The dataset names in a text, each once"""
    text = re.sub(r"https?://\S+", " ", text)
    found = (name.rstrip(".-") for name in _NAME.findall(text))
    # Not "scope:name", say
    return list(
        dict.fromkeys(
            name for name in found if "*" not in name and re.search(r"[\d_.]", name)
        )
    )


def _asked_for(name: str, lookup: dict) -> bool:
    """Whether a lookup asked for exactly this name, and got an answer"""
    if lookup.get("unavailable") or lookup.get("error"):
        return False
    # With an option of ServiceX still on it, a catalogue was asked for another name.
    asked = re.sub(r"\S+\?\w+=\S*", " ", str(lookup.get("input", "")))
    names = names_in(asked)
    scope, _, bare = name.rpartition(":")
    if not scope:
        return any(n == name or n.endswith(f":{name}") for n in names)
    # Some tools take the scope as an argument of its own.
    apart = re.search(rf"(?<![\w.-]){re.escape(scope)}(?![\w.:-])", asked)
    return name in names or bool(apart and bare in names)


def lookup_note(content: str, tools: list[dict], earlier: list[dict]) -> str:
    """What the page says under an answer about its lookups, and those of `earlier` turns.

    It compares names in the text with what was asked for. ServiceX looks nothing up
    itself, so it can't tell if an answer is right.
    """
    lookups = [tool for tool in tools if not tool.get("unavailable")]
    problems = [tool.get("error") for tool in tools if tool.get("unavailable")]
    before = [tool for tool in earlier if not tool.get("unavailable")]
    names = names_in(content)
    unchecked = [
        name
        for name in names
        if not any(_asked_for(name, lookup) for lookup in lookups + before)
    ]
    parts = []
    if lookups and problems:
        parts.append("The lookup service stopped answering before the end.")
    elif problems:
        problem = _GATEWAY_PROBLEMS.get(problems[0], "couldn't be used")
        parts.append(
            f"The lookup service {problem}, so nothing was looked up for this answer."
        )
    elif not lookups:
        parts.append("Nothing was looked up for this answer.")
    if not lookups and not before:
        parts.append("Check any name it suggests before you use it.")
    elif unchecked:
        it = "it" if len(unchecked) == 1 else "them"
        parts.append(
            f"Not looked up by that exact name: {', '.join(unchecked)}. "
            f"Check {it} before you use {it}."
        )
    elif names and lookups:
        parts.append(
            "The assistant looked up every name in this answer. ServiceX doesn't check "
            "what it says about them: open the list to see what came back."
        )
    elif names:
        parts.append("Every name in it was looked up earlier in this chat.")
    elif lookups:
        parts.append(
            "ServiceX doesn't check what the assistant says about its lookups: open the "
            "list to see what came back."
        )
    return " ".join(parts)


def request_page_url(transform: TransformRequest) -> str:
    """The request's page, for someone who isn't on the site."""
    # The app doesn't know that TLS ends in front of it. Same rule as auth_callback.
    scheme = "http" if "localhost" in request.base_url else "https"
    return url_for(
        "transformation_request",
        id_=transform.request_id,
        _external=True,
        _scheme=scheme,
    )


def lookup_logs(dataset_id: int) -> list[dict]:
    """The DID finder's last log lines about the dataset, oldest first."""
    records = (
        LogMessage.query.filter(
            LogMessage.dataset_id == dataset_id,
            LogMessage.level_no >= LogMessage.LEVELS["INFO"],
        )
        .order_by(LogMessage.timestamp.desc())
        .limit(MAX_LOG_LINES)
    )
    lines: list[dict] = []
    size = 0
    for record in records:
        line = {
            "timestamp": record.timestamp.isoformat() if record.timestamp else None,
            "level": record.level,
            "component": record.component,
            "message": (record.message or "")[:MAX_LOG_LINE_CHARS],
        }
        size += len(json.dumps(line))
        if size > MAX_LOG_BYTES:
            break
        lines.append(line)
    return lines[::-1]


def snapshot(transform: TransformRequest) -> dict:
    """What the agent is told about the failure, as it is now.

    Saved with the diagnosis, so that later turns don't depend on the logs. It leaves out
    who submitted the request.
    """
    selection = transform.selection or ""
    rucio = transform.dataset.did_finder == "rucio"
    return {
        # Not the dataset's lookup_error: another request can clear that
        "error": transform.failure_description,
        "did": transform.did,
        "title": transform.title,
        "selection": selection[:MAX_SELECTION_CHARS],
        "selection_truncated": len(selection) > MAX_SELECTION_CHARS,
        "code_generator_image": transform.code_gen_image,
        "submit_time": transform.submit_time.isoformat(),
        # Which replicas a lookup may use. The agent may well see others.
        "rse_expression": (
            current_app.config.get("AGENT_RSE_EXPRESSION") if rucio else None
        ),
        "logs": lookup_logs(transform.did_id),
    }
