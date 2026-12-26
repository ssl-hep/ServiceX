"""What a turn of the diagnosis agent reads and writes, against a real Postgres as the
orchestrator's role. See conftest.py for what these need."""

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from pg_seed import NEEDS_DB, ORCHESTRATOR_URL
from servicex_orchestrator.activities.diagnosis import (
    MAX_REPLY_CHARS,
    DiagnosisActivities,
)
from servicex_orchestrator.config import Settings
from servicex_orchestrator.db.engine import create_engine
from servicex_orchestrator.models import (
    TURN_FAILED,
    TURN_GONE,
    TURN_READY,
    AgentTurnInput,
    HistoryMessage,
    TurnReply,
)

pytestmark = NEEDS_DB

TOOLS = [{"name": "rucio_list_dids", "input": "mc23:*", "ok": True}]
ITEMS = [{"type": "function_call_output", "output": "raw"}]


@pytest.fixture
def activities(orchestrator):
    return DiagnosisActivities(orchestrator)


@pytest.fixture
async def request_id(seed):
    return await seed.request(
        await seed.dataset("does_not_exist"), status="bad_dataset"
    )


async def run(fn, *args):
    return await ActivityEnvironment().run(fn, *args)


def _reply(request_id, turn=0, attempt=1, status=TURN_READY, content="Try mc23.", **kw):
    return TurnReply(request_id, turn, attempt, status, content, **kw)


async def _saved(seed, request_id):
    return await seed.rows(
        "SELECT m.* FROM diagnosis_messages m JOIN diagnoses d ON d.id = m.diagnosis_id "
        "WHERE d.request_id = :r AND role = 'assistant' ORDER BY m.turn",
        r=request_id,
    )


async def _move_to(seed, request_id, turn, attempt=1):
    """What the app does to start the next turn or attempt."""
    await seed.execute(
        "UPDATE diagnoses SET turn = :t, attempt = :a WHERE request_id = :r",
        r=request_id,
        t=turn,
        a=attempt,
    )


async def test_the_first_turn_gets_the_snapshot(activities, seed, request_id):
    await seed.diagnosis(request_id)
    context = await run(activities.read_turn_context, AgentTurnInput(request_id, 0, 1))
    assert context.issue == "does_not_exist"
    assert context.snapshot == {"error": "no such dataset"}
    assert (context.message, context.prompt_version, context.history) == (
        None,
        None,
        [],
    )


async def test_a_reply_is_saved_and_read_back(activities, seed, request_id):
    diagnosis_id = await seed.diagnosis(request_id)
    reply = _reply(
        request_id, tools=TOOLS, items=ITEMS, prompt_version="4", trace_id="tr-1"
    )
    assert await run(activities.record_reply, reply) is True
    [row] = await _saved(seed, request_id)
    assert (row.turn, row.attempt, row.status) == (0, 1, "ready")
    assert (row.content, row.tools, row.items) == ("Try mc23.", TOOLS, ITEMS)
    assert row.trace_id == "tr-1"

    await _move_to(seed, request_id, turn=1)
    await seed.message(diagnosis_id, 1, "Are you sure?")
    context = await run(activities.read_turn_context, AgentTurnInput(request_id, 1, 1))
    assert context.message == "Are you sure?"
    assert context.prompt_version == "4"
    assert context.history == [HistoryMessage(0, "assistant", "Try mc23.", ITEMS)]


async def test_saving_twice_changes_nothing(activities, seed, request_id):
    """The activity is retried when its answer is lost."""
    await seed.diagnosis(request_id)
    for _ in range(2):
        assert await run(activities.record_reply, _reply(request_id)) is True
    assert len(await _saved(seed, request_id)) == 1


async def test_a_retry_replaces_the_failed_reply(activities, seed, request_id):
    await seed.diagnosis(request_id)
    await run(
        activities.record_reply, _reply(request_id, status=TURN_FAILED, content="Sorry")
    )
    await _move_to(seed, request_id, turn=0, attempt=2)
    assert await run(activities.record_reply, _reply(request_id, attempt=2)) is True
    [row] = await _saved(seed, request_id)
    assert (row.attempt, row.status, row.content) == (2, "ready", "Try mc23.")


@pytest.mark.parametrize("turn, attempt", [(0, 2), (1, 1)])
async def test_an_abandoned_attempt_can_do_nothing(
    activities, seed, request_id, turn, attempt
):
    await seed.diagnosis(request_id, turn=turn, attempt=attempt)
    assert await run(activities.record_reply, _reply(request_id)) is False
    assert await _saved(seed, request_id) == []
    with pytest.raises(ApplicationError) as err:
        await run(activities.read_turn_context, AgentTurnInput(request_id, 0, 1))
    assert err.value.type == TURN_GONE and err.value.non_retryable


async def test_a_purged_request_stays_gone(activities, seed, request_id):
    await seed.diagnosis(request_id)
    await seed.execute("DELETE FROM requests WHERE request_id = :r", r=request_id)
    assert await run(activities.record_reply, _reply(request_id)) is False
    assert not await seed.rows(
        "SELECT 1 FROM diagnoses WHERE request_id = :r", r=request_id
    )


async def test_history_leaves_out_failed_replies(activities, seed, request_id):
    diagnosis_id = await seed.diagnosis(request_id)
    await run(activities.record_reply, _reply(request_id))
    await _move_to(seed, request_id, turn=1)
    await seed.message(diagnosis_id, 1, "First?")
    await run(
        activities.record_reply,
        _reply(request_id, turn=1, status=TURN_FAILED, content="Sorry"),
    )
    await _move_to(seed, request_id, turn=2)
    await seed.message(diagnosis_id, 2, "Second?")
    context = await run(activities.read_turn_context, AgentTurnInput(request_id, 2, 1))
    assert [m.content for m in context.history] == ["Try mc23.", "First?"]
    assert context.message == "Second?"


async def test_the_first_prompt_version_is_kept(activities, seed, request_id):
    await seed.diagnosis(request_id)
    for turn, version in enumerate(["4", "5"]):
        await _move_to(seed, request_id, turn=turn)
        await run(
            activities.record_reply,
            _reply(request_id, turn=turn, prompt_version=version),
        )
    assert (
        await seed.scalar(
            "SELECT prompt_version FROM diagnoses WHERE request_id = :r", r=request_id
        )
        == "4"
    )


async def test_awkward_replies_are_saved(activities, seed, request_id):
    await seed.diagnosis(request_id)
    long = "\x00" + "x" * (MAX_REPLY_CHARS + 1)
    items = [{"output": "y" * 600_000}]
    assert await run(
        activities.record_reply, _reply(request_id, content=long, items=items)
    )
    [row] = await _saved(seed, request_id)
    assert row.content == "x" * MAX_REPLY_CHARS
    assert row.items is None


async def test_errors_dont_quote_the_chat(seed, orchestrator, request_id):
    """An activity's error is logged with the request, where every user can read it."""
    engine = create_engine(Settings.from_env({"DATABASE_URL": ORCHESTRATOR_URL}))
    try:
        await seed.diagnosis(request_id)
        with pytest.raises(Exception) as err:
            await run(
                DiagnosisActivities(engine).record_reply,
                _reply(request_id, content="secret", trace_id="t" * 65),
            )
        assert "secret" not in str(err.value)
    finally:
        await engine.dispose()
