"""The agent's Pydantic data converter against Temporal's default one, which the app and
the orchestrator use. What one writes, the other has to read as the same thing."""

import dataclasses

import pytest
from temporalio.converter import DataConverter

from servicex_agent.config import Settings
from servicex_agent.contract import (
    AgentTurnInput,
    AgentTurnResult,
    HistoryMessage,
    TurnContext,
    TurnReply,
)
from servicex_agent.llm import build_plugin

DEFAULT = DataConverter.default
AGENT = build_plugin(Settings(stub=True)).data_converter(None)

# What a snapshot and an agent's items can hold: every JSON type, and text that needs
# escaping
AWKWARD = {
    "error": 'μ-\u2028 "quoted" \\ </snapshot> \x00 \U0001f600',
    "submit_time": "2026-12-01T10:00:00+00:00",
    "title": None,
    "selection_truncated": False,
    "logs": [{"timestamp": "2026-12-01T10:00:00Z", "level": "info", "n": 1.5e300}],
    "empty": [{}, [], ""],
    "big": 2**60,
}
VALUES = [
    AgentTurnInput("r", 3, 2, "queue"),
    TurnContext("does_not_exist", AWKWARD),
    TurnContext(
        "does_not_exist",
        AWKWARD,
        message="Are you sure?",
        prompt_version="servicex-diagnosis-no-tools/3",
        history=[
            HistoryMessage(0, "assistant", "Try mc23.", [AWKWARD, {"role": "x"}]),
            HistoryMessage(1, "user", "Why?"),
        ],
    ),
    TurnReply("r", 0, 1, "failed", "No answer"),
    TurnReply(
        "r",
        0,
        1,
        "ready",
        "Use µ",
        tools=[{"name": "x", "input": "y", "ok": True}],
        items=[AWKWARD],
        prompt_version="built-in-0",
        trace_id="tr-0",
    ),
    AgentTurnResult("ready"),
    True,
]


@pytest.mark.parametrize("value", VALUES, ids=lambda v: type(v).__name__)
@pytest.mark.parametrize(
    "write, read", [(DEFAULT, AGENT), (AGENT, DEFAULT)], ids=["to agent", "from agent"]
)
async def test_both_sides_read_the_same(write, read, value):
    [payload] = await write.encode([value])
    assert await read.decode([payload], [type(value)]) == [value]


async def test_the_app_starts_a_turn_with_a_plain_dict():
    turn = AgentTurnInput("r", 0, 1)
    [payload] = await DEFAULT.encode([dataclasses.asdict(turn)])
    assert await AGENT.decode([payload], [AgentTurnInput]) == [turn]


async def test_an_older_sender_may_leave_out_what_has_a_default():
    [payload] = await DEFAULT.encode([{"issue": "x", "snapshot": {}}])
    assert await AGENT.decode([payload], [TurnContext]) == [TurnContext("x", {})]
    [payload] = await AGENT.encode([TurnContext("x", {})])
    assert await DEFAULT.decode([payload], [TurnContext]) == [TurnContext("x", {})]


def test_the_agent_really_uses_another_converter():
    assert AGENT.payload_converter_class is not DEFAULT.payload_converter_class
