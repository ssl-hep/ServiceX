"""What a turn of the diagnosis agent reads and writes (plan §8.5).

The agent runs in its own deployment, without access to the database, so its workflow
calls these on the orchestrator's queue. The app starts the turns, and says in
`diagnoses` which turn and attempt is the current one. An attempt that isn't can't read
or write anything.

Never log what these handle: the request's log grid is open to every user, and the chat
isn't.
"""

import json
from typing import Any, Optional

from sqlalchemy import and_, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from servicex_orchestrator.activities.datasets import utc_now
from servicex_orchestrator.db.tables import diagnoses, diagnosis_messages
from servicex_orchestrator.models import (
    TURN_GONE,
    TURN_READY,
    AgentTurnInput,
    HistoryMessage,
    TurnContext,
    TurnReply,
)

USER = "user"
ASSISTANT = "assistant"

# Temporal refuses a payload over 2 MiB. Leave room for the rest of the context.
MAX_CONTEXT_BYTES = 1_500_000
# Longer replies are cut, and a longer record of a turn isn't kept.
MAX_REPLY_CHARS = 50_000
MAX_ITEMS_BYTES = 500_000


def _size(value: Any) -> int:
    """Its size in a Temporal payload, which escapes everything outside ASCII."""
    return len(json.dumps(value))


def fit_history(history: list[HistoryMessage], budget: int) -> list[HistoryMessage]:
    """The history cut to `budget` bytes, giving up the oldest parts first.

    The agent's own records of its turns go first, since the text of a reply says most
    of what they hold. Whole messages go only if that isn't enough.
    """
    history = [HistoryMessage(m.turn, m.role, m.content, m.items) for m in history]
    text = [_size(m.content) for m in history]
    items = [_size(m.items) for m in history]
    total = sum(text) + sum(items)
    for i, message in enumerate(history):
        if total <= budget:
            return history
        if message.items is not None:
            message.items = None
            total -= items[i]
    dropped = 0
    while dropped < len(history) and total > budget:
        total -= text[dropped]
        dropped += 1
    return history[dropped:]


def _is_current(input: AgentTurnInput | TurnReply):
    return and_(
        diagnoses.c.request_id == input.request_id,
        diagnoses.c.turn == input.turn,
        diagnoses.c.attempt == input.attempt,
    )


class DiagnosisActivities:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    @activity.defn
    async def read_turn_context(self, input: AgentTurnInput) -> TurnContext:
        """What the agent needs for this turn. Fails with TURN_GONE if the turn is no
        longer the current one, or its request was purged."""
        async with self.engine.connect() as conn:
            diagnosis = (
                await conn.execute(select(diagnoses).where(_is_current(input)))
            ).one_or_none()
            if diagnosis is None:
                raise ApplicationError(
                    f"Turn {input.turn}, attempt {input.attempt} is not the current one",
                    type=TURN_GONE,
                    non_retryable=True,
                )
            messages = (
                await conn.execute(
                    select(diagnosis_messages).where(
                        diagnosis_messages.c.diagnosis_id == diagnosis.id,
                        diagnosis_messages.c.turn <= input.turn,
                        # A failed turn's reply is only an apology
                        or_(
                            diagnosis_messages.c.role == USER,
                            diagnosis_messages.c.status == TURN_READY,
                        ),
                    )
                    # A turn's question before its answer
                    .order_by(
                        diagnosis_messages.c.turn, diagnosis_messages.c.role.desc()
                    )
                )
            ).all()
        question: Optional[str] = None
        history = []
        for m in messages:
            if m.turn < input.turn:
                history.append(HistoryMessage(m.turn, m.role, m.content, m.items))
            elif m.role == USER:
                question = m.content
        budget = MAX_CONTEXT_BYTES - _size(diagnosis.context) - _size(question)
        return TurnContext(
            issue=diagnosis.issue,
            snapshot=diagnosis.context,
            message=question,
            prompt_version=diagnosis.prompt_version,
            history=fit_history(history, budget),
        )

    @activity.defn
    async def record_reply(self, reply: TurnReply) -> bool:
        """Save how the turn ended. Returns False if nobody waits for it any more.

        A retried turn replaces the reply of the attempt before it. The reply of an
        attempt that was given up on is dropped, however late it comes.
        """
        items = reply.items
        if items is not None and _size(items) > MAX_ITEMS_BYTES:
            activity.logger.warning(
                "Turn %d's own record is too large to keep; the next turns only see "
                "its reply",
                reply.turn,
            )
            items = None
        values = dict(
            attempt=reply.attempt,
            # Postgres refuses NUL in text, and the activity would be retried forever.
            content=reply.content.replace("\x00", "")[:MAX_REPLY_CHARS],
            status=reply.status,
            tools=reply.tools,
            items=items,
            trace_id=reply.trace_id,
            created_at=utc_now(),
        )
        columns = diagnosis_messages.c
        row = select(
            diagnoses.c.id,
            literal(reply.turn),
            literal(ASSISTANT),
            *(literal(value, columns[name].type) for name, value in values.items()),
        ).where(_is_current(reply))
        statement = pg_insert(diagnosis_messages).from_select(
            ["diagnosis_id", "turn", "role", *values], row
        )
        statement = statement.on_conflict_do_update(
            index_elements=[columns.diagnosis_id, columns.turn, columns.role],
            set_={name: statement.excluded[name] for name in values},
            where=columns.attempt <= statement.excluded.attempt,
        ).returning(columns.id)
        async with self.engine.begin() as conn:
            saved = (await conn.execute(statement)).one_or_none() is not None
            if saved and reply.prompt_version is not None:
                await conn.execute(
                    update(diagnoses)
                    .where(
                        diagnoses.c.request_id == reply.request_id,
                        diagnoses.c.prompt_version.is_(None),
                    )
                    .values(prompt_version=reply.prompt_version)
                )
        if saved:
            activity.logger.info(
                "Diagnosis turn %d %s (attempt %d)",
                reply.turn,
                reply.status,
                reply.attempt,
            )
        else:
            activity.logger.info(
                "Diagnosis turn %d, attempt %d: reply dropped, nobody waits for it",
                reply.turn,
                reply.attempt,
            )
        return saved

    def all(self) -> list:
        return [self.read_turn_context, self.record_reply]
