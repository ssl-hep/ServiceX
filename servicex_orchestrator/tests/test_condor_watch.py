"""What the log grid says about a request's HTCondor pilots."""

import logging
import time

import pytest

from servicex_orchestrator.backends import condor_watch
from servicex_orchestrator.backends.condor_watch import (
    COMPLETED,
    HELD,
    IDLE,
    RUNNING,
    PilotWatcher,
)

REQUEST_ID = "abc-123"


def _job(proc: int, status: int, **attributes) -> dict:
    return {
        "ClusterId": 24,
        "ProcId": proc,
        "JobStatus": status,
        "EnteredCurrentStatus": int(time.time()),
        "ServiceXGeneration": 1,
        **attributes,
    }


@pytest.fixture
def seen(caplog):
    """seen(jobs) returns the messages that observing them logs."""
    caplog.set_level(logging.INFO, condor_watch.__name__)
    watcher = PilotWatcher("schedd.example.org", "/home/me/logs")

    def observe(*jobs):
        caplog.clear()
        watcher.observe(REQUEST_ID, jobs)
        # Without it the record isn't in the request's log grid
        assert all(r.request_id == REQUEST_ID for r in caplog.records)
        return [r.getMessage() for r in caplog.records]

    observe.watcher = watcher
    observe.caplog = caplog
    return observe


def test_each_change_is_logged_once(seen):
    idle = [_job(0, IDLE), _job(1, IDLE)]
    waiting = ["2 pilots are waiting for a machine on schedd.example.org"]
    assert seen(*idle) == waiting
    assert seen(*idle) == []
    running = _job(0, RUNNING, RemoteHost="slot1_3@worker7.example.org")
    assert seen(running, _job(1, IDLE)) == [
        "Pilot 24.0 is running on worker7.example.org"
    ]
    assert seen(running, _job(1, IDLE)) == []
    done = _job(0, COMPLETED, LastRemoteHost="slot1_3@worker7.example.org")
    assert seen(done, _job(1, IDLE)) == ["Pilot 24.0 finished on worker7.example.org"]
    # Its time in the queue is over
    assert seen(_job(1, IDLE)) == []


def test_a_held_pilot_is_a_warning_with_its_reason_and_log(seen):
    held = _job(
        0,
        HELD,
        HoldReason="the pilot exited with code 1",
        HoldReasonCode=3,
        LastRemoteHost="slot1@worker7",
    )
    assert seen(held) == [
        "Pilot 24.0 is on hold, last on worker7: the pilot exited with code 1 "
        "(log: /home/me/logs/abc-123/transformer-abc-123-1-24-0.log)"
    ]
    assert seen.caplog.records[0].levelno == logging.WARNING
    assert seen() == []  # we remove it ourselves


def test_a_job_that_is_being_spooled_is_not_a_failure(seen):
    assert seen(_job(0, HELD, HoldReasonCode=16)) == []


def test_a_running_pilot_that_vanishes(seen):
    seen(_job(0, RUNNING, RemoteHost="slot1@worker7"))
    assert seen() == ["Pilot 24.0 left the queue without finishing"]
    assert seen() == []


def test_a_long_wait_is_logged_once(seen):
    since = int(time.time()) - 700
    stuck = _job(1, IDLE, EnteredCurrentStatus=since)
    messages = seen(_job(0, IDLE), stuck)
    assert messages[1] == (
        "1 pilots have waited for a machine for more than 10 minutes. To see why: "
        "condor_q -name schedd.example.org -better-analyze 24.1"
    )
    assert seen(_job(0, IDLE), stuck) == []


def test_nothing_after_we_removed_them_until_the_next_launch(seen):
    running = _job(0, RUNNING, RemoteHost="slot1@worker7")
    seen(running)
    seen.watcher.close(REQUEST_ID)
    assert seen() == []
    assert seen(running) == []
    seen.watcher.open(REQUEST_ID)
    assert seen(_job(5, RUNNING)) == ["Pilot 24.5 is running on an unknown machine"]


def test_old_requests_are_forgotten(monkeypatch):
    monkeypatch.setattr(condor_watch, "MAX_REQUESTS", 2)
    watcher = PilotWatcher("schedd")
    for request_id in "abc":
        watcher.observe(request_id, [])
    assert list(watcher._requests) == ["b", "c"]
