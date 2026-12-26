#  Copyright (c) 2021 , IRIS-HEP
#   All rights reserved.
#
#   Redistribution and use in source and binary forms, with or without
#   modification, are permitted provided that the following conditions are met:
#
#   * Redistributions of source code must retain the above copyright notice, this
#     list of conditions and the following disclaimer.
#
#   * Redistributions in binary form must reproduce the above copyright notice,
#     this list of conditions and the following disclaimer in the documentation
#     and/or other materials provided with the distribution.
#
#   * Neither the name of the copyright holder nor the names of its
#     contributors may be used to endorse or promote products derived from
#     this software without specific prior written permission.
#
#   THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
#   AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
#   IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
#   DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
#   FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
#   DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
#   SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
#   CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
#   OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
#   OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.service import RPCError, RPCStatusCode

from servicex_app.models import Diagnosis
from servicex_app.temporal_adaptor import AGENT_TURN_TIMEOUT, TemporalAdaptor


@pytest.fixture
def request_rec():
    return SimpleNamespace(
        request_id="1234",
        did="rucio://mc23:some.dataset",
        did_id=42,
        image="sslhep/servicex_func_adl_xaod_transformer:develop",
        generated_code_dir="my-req",
        transformer_language="python",
        transformer_command="transform_single_file.py",
        result_destination="object-store",
        result_format="parquet",
    )


@pytest.fixture
def mock_connect(mocker):
    client = MagicMock()
    client.start_workflow = AsyncMock(
        return_value=SimpleNamespace(result_run_id="run-1")
    )
    client.get_workflow_handle = MagicMock(
        return_value=SimpleNamespace(cancel=AsyncMock())
    )
    return mocker.patch(
        "servicex_app.temporal_adaptor.Client.connect",
        new=AsyncMock(return_value=client),
    )


def test_no_connection_until_first_use(mock_connect):
    TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")
    mock_connect.assert_not_called()


def test_start_transform_request(mock_connect, request_rec):
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")

    run_id = adaptor.start_transform_request(request_rec, "rucio", 20)

    assert run_id == "run-1"
    mock_connect.assert_awaited_once_with("temporal:7233", namespace="servicex")
    client = mock_connect.return_value
    client.start_workflow.assert_awaited_once_with(
        "TransformRequestWorkflow",
        {
            "request_id": "1234",
            "did": "rucio://mc23:some.dataset",
            "did_scheme": "rucio",
            "dataset_id": 42,
            "image": "sslhep/servicex_func_adl_xaod_transformer:develop",
            "generated_code_dir": "my-req",
            "transformer_language": "python",
            "transformer_command": "transform_single_file.py",
            "result_destination": "object-store",
            "result_format": "parquet",
            "max_workers": 20,
        },
        id="transform-1234",
        task_queue="servicex-orchestrator",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


def test_reuses_connection(mock_connect, request_rec):
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")
    adaptor.start_transform_request(request_rec, "rucio", 20)
    adaptor.start_transform_request(request_rec, "rucio", 20)
    assert mock_connect.await_count == 1
    assert mock_connect.return_value.start_workflow.await_count == 2


def test_connection_error_propagates(mocker, request_rec):
    mocker.patch(
        "servicex_app.temporal_adaptor.Client.connect",
        new=AsyncMock(side_effect=RuntimeError("unreachable")),
    )
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")
    with pytest.raises(RuntimeError, match="unreachable"):
        adaptor.start_transform_request(request_rec, "rucio", 20)


def test_cancel_transform_request(mock_connect):
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")

    assert adaptor.cancel_transform_request("1234") is True

    client = mock_connect.return_value
    # No run id: the cancel goes to whichever run is current.
    client.get_workflow_handle.assert_called_once_with("transform-1234")
    client.get_workflow_handle.return_value.cancel.assert_awaited_once_with()


def test_cancel_with_no_open_workflow(mock_connect):
    handle = mock_connect.return_value.get_workflow_handle.return_value
    handle.cancel.side_effect = RPCError(
        "workflow execution already completed", RPCStatusCode.NOT_FOUND, b""
    )
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")

    assert adaptor.cancel_transform_request("1234") is False


def test_cancel_other_rpc_error_propagates(mock_connect):
    handle = mock_connect.return_value.get_workflow_handle.return_value
    handle.cancel.side_effect = RPCError("nope", RPCStatusCode.PERMISSION_DENIED, b"")
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "servicex-orchestrator")

    with pytest.raises(RPCError, match="nope"):
        adaptor.cancel_transform_request("1234")


def test_start_agent_turn(mock_connect):
    adaptor = TemporalAdaptor("temporal:7233", "servicex", "my-orchestrator")

    assert adaptor.start_agent_turn("1234", turn=2, attempt=3) == "run-1"

    mock_connect.return_value.start_workflow.assert_awaited_once_with(
        "AgentTurnWorkflow",
        {
            "request_id": "1234",
            "turn": 2,
            "attempt": 3,
            "orchestrator_queue": "my-orchestrator",
        },
        id="diagnosis-1234-turn-2",
        task_queue="servicex-agent",
        execution_timeout=timedelta(minutes=15),
        id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING,
    )


def test_start_agent_turn_gives_up_for_good(mocker, mock_connect):
    """A start that gets through late would end the run of a newer attempt."""
    mocker.patch("servicex_app.temporal_adaptor.AGENT_START_SECONDS", 0.05)
    cancelled = threading.Event()

    async def hang(*args, **kwargs):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    mock_connect.return_value.start_workflow.side_effect = hang
    with pytest.raises(TimeoutError):
        TemporalAdaptor("temporal:7233", "servicex", "queue").start_agent_turn(
            "1234", 0, 1
        )
    assert cancelled.wait(5)


def test_a_turn_ends_before_the_app_gives_up_on_it():
    assert AGENT_TURN_TIMEOUT < Diagnosis.TURN_DEADLINE
