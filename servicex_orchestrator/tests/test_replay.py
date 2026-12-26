"""Replay recorded histories against today's code (plan §12).

A workflow that is running during an upgrade replays its history on the new code. A
change to the commands it issues fails here instead of in production; guard such a change
with `workflow.patched()`.

The histories in tests/histories/ were recorded in December 2026, before the fix for
cancels that arrive during an activity. Don't record them again to make a test pass: add
new ones, for new behavior, next to them.
"""

from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from servicex_orchestrator.workflows import WORKFLOWS

HISTORIES = Path(__file__).parent / "histories"


@pytest.mark.parametrize("name", ["complete", "bad_dataset", "canceled"])
async def test_transform_request_replays(name):
    history = WorkflowHistory.from_json(
        f"transform-replay-{name}",
        (HISTORIES / f"transform_request_{name}.json").read_text(),
    )
    await Replayer(workflows=WORKFLOWS).replay_workflow(history)
