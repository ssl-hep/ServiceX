from unittest.mock import Mock, patch
import subprocess

import pytest

from transformer_sidecar import grid_activity as grid


def test_counters():
    data = """0 0 192.0.2.11:4242 192.0.2.22:1094 cubic bytes_received:400
0 0 192.0.2.11:4245 192.0.2.99:1094 cubic bytes_received:999
0 0 192.0.2.11:4243 [::ffff:192.0.2.22]:1094 cubic bytes_received:80
0 0 192.0.2.11:4244 192.0.2.22:1094 cubic bytes_sent:50"""
    with patch.object(subprocess, "check_output", return_value=data) as command:
        assert sorted(grid.counters(1094, {grid.address("192.0.2.22")}).values()) == [
            80,
            400,
        ]
        assert command.call_args.args[0][-1] == "1094"


def test_sample():
    stop, logger = Mock(), Mock()
    stop.wait.side_effect = [False, False, False, True]
    stop.is_set.return_value = False
    values = [{"old": 1, "a": 100}, {"new": 1200, "a": 300}, {"a": 300}]
    with patch.object(grid, "counters", side_effect=values), patch.object(
        grid.time, "monotonic", side_effect=[0, 10, 20]
    ):
        grid.sample(stop, 1094, "127.0.0.1", logger, {"file_id": 1})
    assert [c.kwargs["extra"]["rx_bps"] for c in logger.info.call_args_list] == [20, 0]


def test_unavailable():
    stop, logger = Mock(), Mock()
    stop.wait.return_value = False
    stop.is_set.return_value = False
    with patch.object(grid, "counters", side_effect=FileNotFoundError):
        grid.sample(stop, 443, "127.0.0.1", logger, {})
    logger.info.assert_not_called()


def test_stop_on_error():
    with patch.object(grid, "Thread") as thread:
        with pytest.raises(RuntimeError):
            with grid.monitor_input("root://cache:1194//root://source/x", Mock(), {}):
                raise RuntimeError("science error")
        stop, port, host, *_ = thread.call_args.kwargs["args"]
        assert host == "cache" and port == 1194 and stop.is_set()
        thread.return_value.join.assert_called_once()


def test_skip_local():
    with patch.object(grid, "Thread") as thread:
        with grid.monitor_input("/data/file", Mock(), {}):
            thread.assert_not_called()


@pytest.mark.parametrize("before_dns", [True, False])
def test_read_ends_before_baseline(before_dns):
    stop, logger = Mock(), Mock()
    stop.wait.return_value = before_dns
    stop.is_set.return_value = True
    with patch.object(grid.socket, "getaddrinfo") as resolve, patch.object(
        grid, "counters"
    ) as counters:
        grid.sample(stop, 1094, "source", logger, {})
        assert resolve.called == (not before_dns)
        counters.assert_not_called()
        logger.info.assert_not_called()


def test_sampler_start_failure_does_not_block_science():
    with patch.object(grid, "Thread") as thread:
        thread.return_value.start.side_effect = RuntimeError("thread unavailable")
        with grid.monitor_input("https://source/file", Mock(), {}):
            thread.return_value.start.assert_called_once()
        thread.return_value.join.assert_not_called()
