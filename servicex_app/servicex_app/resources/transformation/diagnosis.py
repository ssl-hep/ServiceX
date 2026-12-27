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
"""The API of a failed request's diagnosis and the chat about it (plan §8.7)."""

from datetime import datetime
from typing import Optional

from flask import current_app, request
from sqlalchemy.exc import IntegrityError

from servicex_app.decorators import auth_required
from servicex_app.diagnosis import (
    MAX_MESSAGE_CHARS,
    TooManyStarts,
    agent_enabled,
    can_see_diagnosis,
    chat_limit,
    count_start,
    csrf_protected,
    lookup_logs,
    lookup_note,
    requesting_user,
    snapshot,
)
from servicex_app.models import (
    Diagnosis,
    DiagnosisMessage,
    DiagnosisStart,
    TransformRequest,
    db,
)
from servicex_app.resources.servicex_resource import ServiceXResource
from servicex_app.temporal_adaptor import TemporalAdaptor

ISO_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


class _DiagnosisResource(ServiceXResource):
    @classmethod
    def make_api(cls, temporal_adaptor: TemporalAdaptor):
        cls.temporal_adaptor = temporal_adaptor

    @staticmethod
    def _find(request_id: str):
        """The failed request, or the response that says why there is nothing here.

        Checks access before saying anything about the request's diagnosis.
        """
        transform = TransformRequest.lookup(request_id) if agent_enabled() else None
        if transform is None:
            return None, ({"message": f"No diagnosis for request {request_id}"}, 404)
        if not can_see_diagnosis(transform):
            message = "Only the user who submitted a request can see its diagnosis"
            return None, ({"message": message}, 403)
        if transform.diagnosis_state is None:
            return None, ({"message": f"No diagnosis for request {request_id}"}, 404)
        return transform, None

    def _start_turn(
        self,
        transform: TransformRequest,
        diagnosis: Diagnosis,
        counted: Optional[DiagnosisStart] = None,
    ):
        """Start the current turn, which is already saved. The row's lock is gone by now,
        so a slow Temporal holds up nobody else."""
        request_id = transform.request_id
        counted_id = counted.id if counted else None
        turn, attempt = diagnosis.turn, diagnosis.attempt
        try:
            self.temporal_adaptor.start_agent_turn(request_id, turn, attempt)
        except Exception:
            current_app.logger.exception(
                "Could not start a diagnosis turn", extra={"request_id": request_id}
            )
            # Shows the turn as failed, so it can be retried right away. If it did start
            # after all, its reply still counts.
            Diagnosis.query.filter_by(
                request_id=request_id, turn=turn, attempt=attempt
            ).update({"turn_started_at": None})
            # It cost nothing, so it doesn't count
            DiagnosisStart.query.filter_by(id=counted_id).delete()
            db.session.commit()
            return {"message": "The assistant can't be reached. Try again later."}, 503
        return {"turn": turn, "attempt": attempt}, 202


class TransformationDiagnosis(_DiagnosisResource):
    @auth_required
    def get(self, request_id: str):
        """The diagnosis and the chat, for the request's page to poll."""
        transform, refused = self._find(request_id)
        if refused:
            return refused
        diagnosis = transform.diagnosis
        result = {
            "request-id": transform.request_id,
            "issue": (
                diagnosis.issue if diagnosis else transform.dataset.lookup_status.value
            ),
            "error": transform.failure_description,
            "state": Diagnosis.ON_DEMAND,
            "turn": None,
            "can-retry": False,
            "can-reply": False,
            # Why the chat takes no more messages, once it doesn't
            "chat-limit": None,
            "messages": [],
        }
        if diagnosis is None:
            return result
        self._mark_viewed(transform, diagnosis)
        state = diagnosis.state
        return {
            **result,
            "state": state,
            "turn": diagnosis.turn,
            "can-retry": state == Diagnosis.FAILED,
            "can-reply": _can_reply(diagnosis, state),
            "chat-limit": chat_limit(diagnosis.turn),
            "messages": _messages_json(
                [
                    message
                    for message in diagnosis.messages
                    # While a turn is tried again, not the reply of the attempt before
                    if message.role == DiagnosisMessage.USER
                    or message.turn < diagnosis.turn
                    or message.attempt == diagnosis.attempt
                ]
            ),
        }

    @auth_required
    @csrf_protected
    def post(self, request_id: str):
        """Start the diagnosis. Nothing happens before the user asks for it."""
        if not request.is_json:
            return {"message": "Send JSON"}, 400
        transform, refused = self._find(request_id)
        if refused:
            return refused
        if transform.diagnosis is not None:
            return {"message": "The diagnosis was already started"}, 409
        diagnosis = Diagnosis(
            request_id=transform.request_id,
            issue=transform.dataset.lookup_status.value,
            context=snapshot(transform),
            turn=0,
            attempt=1,
            turn_started_at=datetime.utcnow(),
        )
        db.session.add(diagnosis)
        try:
            db.session.flush()
        except IntegrityError:
            # A double click, which counts once
            db.session.rollback()
            return {"message": "The diagnosis was already started"}, 409
        try:
            counted = count_start()
        except TooManyStarts as err:
            return _too_many(err)
        db.session.commit()
        return self._start_turn(transform, diagnosis, counted)

    @staticmethod
    def _mark_viewed(transform: TransformRequest, diagnosis: Diagnosis) -> None:
        """Note when the submitter first saw an answer; an admin's look doesn't count."""
        if diagnosis.viewed_at or diagnosis.first_state != Diagnosis.READY:
            return
        if current_app.config.get("ENABLE_AUTH"):
            user = requesting_user()
            if user is None or user.id != transform.submitted_by:
                return
        diagnosis.viewed_at = datetime.utcnow()
        db.session.commit()


class DiagnosisMessages(_DiagnosisResource):
    @auth_required
    @csrf_protected
    def post(self, request_id: str):
        """Send a message (`{"message": "..."}`), or have a failed turn tried again
        (`{"retry": true}`). Either starts a turn, one at a time."""
        body = request.get_json(silent=True)
        retry = isinstance(body, dict) and body.get("retry") is True
        message = None if retry else _message_text(body)
        if not retry and message is None:
            return {
                "message": f"Send a message of 1 to {MAX_MESSAGE_CHARS} characters"
            }, 400

        transform, refused = self._find(request_id)
        if refused:
            return refused
        # Whoever posts at the same time waits here, and then finds the turn pending.
        diagnosis = (
            Diagnosis.query.filter_by(request_id=transform.request_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if diagnosis is not None:
            # Read before the lock, to see if there is anything here
            db.session.expire(diagnosis, ["messages"])
        conflict = _conflict(diagnosis, retry)
        if conflict:
            db.session.rollback()
            return {"message": conflict}, 409

        counted = None
        if retry:
            try:
                counted = count_start()
            except TooManyStarts as err:
                return _too_many(err)
            diagnosis.attempt += 1
        else:
            diagnosis.turn += 1
            diagnosis.attempt = 1
            db.session.add(
                DiagnosisMessage(
                    diagnosis_id=diagnosis.id,
                    turn=diagnosis.turn,
                    attempt=1,
                    role=DiagnosisMessage.USER,
                    content=message,
                )
            )
        diagnosis.turn_started_at = datetime.utcnow()
        if not diagnosis.context.get("logs"):
            # Logs are shipped with a delay, so a quick click may have come before them.
            diagnosis.context = {
                **diagnosis.context,
                "logs": lookup_logs(transform.did_id),
            }
        db.session.commit()
        return self._start_turn(transform, diagnosis, counted)


def _too_many(err: TooManyStarts):
    db.session.rollback()
    return {"message": str(err)}, 429, {"Retry-After": str(err.seconds)}


def _message_text(body) -> Optional[str]:
    """The user's message, or None if there is none or it is too long."""
    text = body.get("message") if isinstance(body, dict) else None
    if not isinstance(text, str):
        return None
    # Postgres refuses NUL in text
    text = text.replace("\x00", "").strip()
    return text if 0 < len(text) <= MAX_MESSAGE_CHARS else None


def _can_reply(diagnosis: Diagnosis, state: str) -> bool:
    """After the diagnosis itself is there. A failed turn can also be passed over."""
    return (
        diagnosis.first_state == Diagnosis.READY
        and state != Diagnosis.PENDING
        and chat_limit(diagnosis.turn) is None
    )


def _conflict(diagnosis: Optional[Diagnosis], retry: bool) -> Optional[str]:
    """Why no turn can start now."""
    if diagnosis is None:
        return "Start the diagnosis first"
    state = diagnosis.state
    if state == Diagnosis.PENDING:
        return "The assistant is still working on the last message"
    if retry:
        return None if state == Diagnosis.FAILED else "There is nothing to retry"
    if _can_reply(diagnosis, state):
        return None
    return chat_limit(diagnosis.turn) or "There is no diagnosis yet"


def _messages_json(messages: list[DiagnosisMessage]) -> list[dict]:
    result, lookups = [], []
    for message in messages:
        shown = _message_json(message)
        if shown.get("status") == Diagnosis.READY:
            shown["note"] = lookup_note(message.content, shown["tools"], lookups)
            lookups += shown["tools"]
        result.append(shown)
    return result


def _message_json(message: DiagnosisMessage) -> dict:
    result = {
        "turn": message.turn,
        "role": message.role,
        "content": message.content,
        "created-at": message.created_at.strftime(ISO_FORMAT),
    }
    if message.role == DiagnosisMessage.ASSISTANT:
        result["status"] = message.status
        result["tools"] = message.tools or []
    return result
