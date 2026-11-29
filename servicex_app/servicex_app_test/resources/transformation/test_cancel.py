from unittest.mock import MagicMock

import pytest

from servicex_app.models import TransformRequest, TransformStatus
from servicex_app.temporal_adaptor import TemporalAdaptor
from servicex_app_test.resource_test_base import ResourceTestBase

URL = "/servicex/transformation/1234/cancel"


class TestTransformCancel(ResourceTestBase):
    module = "servicex_app.resources.transformation.cancel"

    @pytest.fixture(params=["get", "post"])
    def http_method(self, request):
        return request.param

    @pytest.fixture
    def mock_temporal(self) -> MagicMock:
        adaptor = MagicMock(TemporalAdaptor)
        adaptor.cancel_transform_request.return_value = True
        return adaptor

    @pytest.fixture
    def fake_transform(self, mocker) -> TransformRequest:
        fake = self._generate_transform_request()
        fake.save_to_db = mocker.Mock()
        mocker.patch(f"{self.module}.TransformRequest.lookup", return_value=fake)
        return fake

    def _client(self, mock_temporal):
        return self._test_client(temporal_adaptor=mock_temporal)

    @pytest.mark.parametrize(
        "status",
        [
            TransformStatus.submitted,
            TransformStatus.lookup,
            TransformStatus.pending_lookup,
            TransformStatus.running,
        ],
    )
    def test_cancels_workflow(self, http_method, mock_temporal, fake_transform, status):
        fake_transform.status = status
        client = self._client(mock_temporal)

        resp = getattr(client, http_method)(URL)

        assert resp.status_code == 200
        mock_temporal.cancel_transform_request.assert_called_once_with("1234")
        assert fake_transform.status == TransformStatus.canceled
        assert fake_transform.finish_time is not None

    def test_no_open_workflow_still_cancels(
        self, http_method, mock_temporal, fake_transform
    ):
        fake_transform.status = TransformStatus.running
        mock_temporal.cancel_transform_request.return_value = False
        client = self._client(mock_temporal)

        resp = getattr(client, http_method)(URL)

        assert resp.status_code == 200
        assert fake_transform.status == TransformStatus.canceled
        assert fake_transform.finish_time is not None

    def test_temporal_error_leaves_request_alone(
        self, http_method, mock_temporal, fake_transform
    ):
        fake_transform.status = TransformStatus.running
        mock_temporal.cancel_transform_request.side_effect = RuntimeError("unreachable")
        client = self._client(mock_temporal)

        resp = getattr(client, http_method)(URL)

        assert resp.status_code == 503
        assert "unreachable" in resp.json["message"]
        assert fake_transform.status == TransformStatus.running
        assert fake_transform.finish_time is None
        fake_transform.save_to_db.assert_not_called()

    def test_complete_is_not_sent_to_temporal(
        self, http_method, mock_temporal, fake_transform
    ):
        fake_transform.status = TransformStatus.complete
        client = self._client(mock_temporal)

        resp = getattr(client, http_method)(URL)

        assert resp.status_code == 400
        mock_temporal.cancel_transform_request.assert_not_called()

    def test_404(self, http_method, mock_temporal):
        client = self._client(mock_temporal)

        resp = getattr(client, http_method)(URL)

        assert resp.status_code == 404
        assert "Transformation request not found" in resp.json["message"]
        mock_temporal.cancel_transform_request.assert_not_called()
