"""Cutting the chat history to what fits in a Temporal payload."""

from servicex_orchestrator.activities.diagnosis import fit_history
from servicex_orchestrator.models import HistoryMessage


def _history():
    return [
        HistoryMessage(0, "assistant", "a" * 100, [{"out": "x" * 1000}]),
        HistoryMessage(1, "user", "b" * 100),
        HistoryMessage(1, "assistant", "c" * 100, [{"out": "y" * 1000}]),
    ]


def test_a_short_history_is_kept_whole():
    assert fit_history(_history(), 10_000) == _history()


def test_the_oldest_items_go_first():
    first, question, last = fit_history(_history(), 1_500)
    assert first.items is None and first.content == "a" * 100
    assert question.content == "b" * 100
    assert last.items == [{"out": "y" * 1000}]


def test_then_the_oldest_messages():
    assert [m.content[0] for m in fit_history(_history(), 250)] == ["b", "c"]
    assert fit_history(_history(), 0) == []


def test_text_outside_ascii_counts_as_it_is_sent():
    history = [HistoryMessage(0, "assistant", "é" * 100)]
    assert fit_history(history, 300) == []


def test_the_input_is_left_alone():
    history = _history()
    fit_history(history, 0)
    assert history == _history()
