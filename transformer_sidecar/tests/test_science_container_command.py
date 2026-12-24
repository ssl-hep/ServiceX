# Copyright (c) 2024, IRIS-HEP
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
import os
import shutil
import socket
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

from transformer_sidecar.science_container_command import (
    ScienceContainerCommand,
    ScienceContainerException,
)

SOCKET_PATH = "/servicex/output/sidecar.sock"
WATCH_SH = Path(__file__).parent.parent / "scripts" / "watch.sh"


@pytest.fixture
def mock_socket(mocker):
    mock_socket = mocker.patch(
        "transformer_sidecar.science_container_command.socket.socket"
    )
    mock_socket_instance = MagicMock()
    mock_socket.return_value = mock_socket_instance
    mock_socket_instance.accept.return_value = MagicMock(), MagicMock()
    return mock_socket


@pytest.fixture
def mock_os(mocker):
    return mocker.patch("transformer_sidecar.science_container_command.os")


def test_connect(mock_socket, mock_os):
    mock_os.getpid.return_value = 42
    mock_socket_instance = mock_socket.return_value

    _ = ScienceContainerCommand(SOCKET_PATH)

    mock_socket.assert_called_once_with(socket.AF_UNIX, socket.SOCK_STREAM)
    # Bound under a staging name, so watch.sh never sees a socket that isn't ready
    staging = f"{SOCKET_PATH}.42"
    mock_socket_instance.bind.assert_called_once_with(staging)
    mock_os.chmod.assert_called_once_with(staging, 0o666)
    mock_socket_instance.listen.assert_called_once()
    mock_os.rename.assert_called_once_with(staging, SOCKET_PATH)
    mock_socket_instance.accept.assert_called_once()


def test_connect_removes_a_stale_socket(mock_socket, mock_os):
    mock_os.getpid.return_value = 42
    mock_os.unlink.side_effect = [FileNotFoundError(), None]

    _ = ScienceContainerCommand(SOCKET_PATH)

    assert mock_os.unlink.call_args_list == [
        call(f"{SOCKET_PATH}.42"),
        call(SOCKET_PATH),
    ]


def test_sync(mock_socket, mock_os):
    scc = ScienceContainerCommand(SOCKET_PATH)
    scc.conn.recv.return_value = b"GeT"
    scc.synch()
    scc.conn.recv.assert_called_once_with(4096)


def test_sync_fail(mock_socket, mock_os):
    scc = ScienceContainerCommand(SOCKET_PATH)
    scc.conn.recv.return_value = None
    with pytest.raises(ScienceContainerException) as exc_info:
        scc.synch()

    # Verify that the exception message is as expected
    assert str(exc_info.value) == "problem in getting GeT"


def test_send(mock_socket, mock_os):
    scc = ScienceContainerCommand(SOCKET_PATH)
    transform_request = {"foo": "bar"}
    scc.send(transform_request)
    scc.conn.send.assert_called_once_with(b'{"foo": "bar"}\n')


def test_await_response(mock_socket, mock_os):
    scc = ScienceContainerCommand(SOCKET_PATH)
    scc.conn.recv.return_value = b"status"
    assert scc.await_response() == "status"
    scc.conn.recv.assert_called_once_with(4096)


def test_confirm(mock_socket, mock_os):
    scc = ScienceContainerCommand(SOCKET_PATH)
    scc.confirm()
    scc.conn.send.assert_called_once_with(b"confirmed.\n")


def test_close(mock_socket, mock_os):
    scc = ScienceContainerCommand(SOCKET_PATH)
    mock_os.unlink.reset_mock()
    scc.close()
    scc.conn.send.assert_called_once_with(b"stop.\n")
    scc.conn.close.assert_called_once()
    scc.serv.close.assert_called_once()
    mock_os.unlink.assert_called_once_with(SOCKET_PATH)


# The real watch.sh against the real sidecar end, over a real socket


def _nc_has_unix_sockets() -> bool:
    if shutil.which("nc") is None:
        return False
    help_text = subprocess.run(
        ["nc", "-h"], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    return "-U" in help_text.stdout + help_text.stderr


needs_watch_sh_tools = pytest.mark.skipif(
    shutil.which("jq") is None or not _nc_has_unix_sockets(),
    reason="watch.sh needs jq and an nc with -U",
)


@pytest.fixture
def shared_dir():
    # Not tmp_path: macOS caps a socket path at 104 bytes
    path = Path(tempfile.mkdtemp(prefix="sx-", dir="/tmp"))
    (path / "scripts").mkdir()
    shutil.copy(WATCH_SH, path / "scripts")
    (path / "req").mkdir()
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _start_watch_sh(shared: Path, exit_code: int, env=None):
    transform = shared / "transform.sh"
    transform.write_text(f'echo "transforming $1 -> $2 as $3"\nexit {exit_code}\n')
    # No socket argument: watch.sh finds sidecar.sock next to its scripts/ directory
    return subprocess.Popen(
        [
            "bash",
            str(shared / "scripts" / "watch.sh"),
            "bash",
            str(transform),
            str(shared / "req"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _round_trip(shared_dir: Path, exit_code: int, status: str, env=None) -> None:
    """One file through watch.sh, which should answer with `status`."""
    # watch.sh starts first and waits for the sidecar's socket to appear
    watch = _start_watch_sh(shared_dir, exit_code, env)
    sidecar = {}
    accept = threading.Thread(
        target=lambda: sidecar.update(
            scc=ScienceContainerCommand(str(shared_dir / "sidecar.sock"))
        )
    )
    accept.start()
    accept.join(timeout=30)
    assert "scc" in sidecar, "watch.sh never connected"
    scc = sidecar["scc"]

    try:
        scc.synch()
        scc.send(
            {
                "downloadPath": "root://in.root",
                "safeOutputFileName": "out.parquet",
                "result-format": "parquet",
            }
        )
        assert scc.await_response() == status
        scc.confirm()
        # It asks for the next file; the sidecar has none and stops it
        scc.synch()
    finally:
        scc.close()

    out, err = watch.communicate(timeout=30)
    assert watch.returncode == 0, err
    assert (
        "transforming root://in.root -> out.parquet as parquet"
        in (shared_dir / "req" / "abc.log").read_text()
    )
    assert not (shared_dir / "sidecar.sock").exists()


@needs_watch_sh_tools
@pytest.mark.parametrize(
    "exit_code, status", [(0, "success."), (1, "failure.")], ids=["ok", "fails"]
)
def test_watch_sh_round_trip(shared_dir, exit_code, status):
    _round_trip(shared_dir, exit_code, status)
    # The chunk for Vector: a header, then the output
    [chunk] = (shared_dir / "req").glob("science.*.log")
    header, output = chunk.read_text().splitlines()
    assert header == f"servicex-chunk {chunk.name}"
    assert output.startswith("transforming root://in.root")


@needs_watch_sh_tools
def test_watch_sh_without_chunks(shared_dir):
    _round_trip(shared_dir, 0, "success.", env=dict(os.environ, SCIENCE_LOG_CHUNKS="0"))
    assert [p.name for p in (shared_dir / "req").iterdir()] == ["abc.log"]


def test_watch_sh_refuses_an_nc_without_unix_sockets(shared_dir):
    # A stand-in for netcat-traditional, whose help lists no -U
    bin_dir = shared_dir / "bin"
    bin_dir.mkdir()
    fake_nc = bin_dir / "nc"
    fake_nc.write_text('#!/bin/sh\necho "[v1.10-48]"\necho "-u UDP mode" >&2\n')
    fake_nc.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

    watch = _start_watch_sh(shared_dir, 0, env=env)
    _, err = watch.communicate(timeout=30)

    assert watch.returncode == 1
    assert "no Unix-socket support (-U)" in err
