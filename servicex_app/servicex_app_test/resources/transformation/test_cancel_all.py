from unittest.mock import MagicMock, call

import pytest

from servicex_app.models import TransformStatus
from servicex_app.resources.servicex_resource import ServiceXResource
from servicex_app.temporal_adaptor import TemporalAdaptor
from servicex_app_test.resource_test_base import ResourceTestBase


class TestCancelAllTransform(ResourceTestBase):
    module = "servicex_app.resources.transformation.cancel_all"
    URL = "/servicex/transformation/cancel-all"

    @pytest.fixture
    def mock_temporal(self) -> MagicMock:
        adaptor = MagicMock(TemporalAdaptor)
        adaptor.cancel_transform_request.return_value = True
        return adaptor

    @pytest.fixture
    def mock_transform_request_cls(self, mocker):
        return mocker.patch(f"{self.module}.TransformRequest")

    @pytest.fixture
    def client(self, mock_jwt_extended, mock_requesting_user, mock_temporal):
        return self._test_client(
            extra_config={"ENABLE_AUTH": True}, temporal_adaptor=mock_temporal
        )

    def _transforms(self, mock_cls, *ids):
        transforms = []
        for request_id in ids:
            t = self._generate_transform_request()
            t.request_id = request_id
            t.status = TransformStatus.running
            transforms.append(t)
        mock_cls.active_user_transformations.return_value = transforms
        return transforms

    def test_cancels_each_workflow(
        self, client, mock_temporal, mock_transform_request_cls
    ):
        t1, t2 = self._transforms(mock_transform_request_cls, "aaa-111", "bbb-222")

        with client.application.app_context():
            resp = client.post(self.URL, headers=self.fake_header())

        assert resp.status_code == 200
        assert set(resp.json["canceled"]) == {"aaa-111", "bbb-222"}
        mock_temporal.cancel_transform_request.assert_has_calls(
            [call("aaa-111"), call("bbb-222")]
        )
        assert t1.status == TransformStatus.canceled
        assert t2.status == TransformStatus.canceled
        assert t1.finish_time is not None

    def test_no_active_transforms(
        self, client, mock_temporal, mock_transform_request_cls
    ):
        self._transforms(mock_transform_request_cls)

        with client.application.app_context():
            resp = client.post(self.URL, headers=self.fake_header())

        assert resp.status_code == 200
        assert resp.json["canceled"] == []
        mock_temporal.cancel_transform_request.assert_not_called()

    def test_no_open_workflow_still_cancels(
        self, client, mock_temporal, mock_transform_request_cls
    ):
        (t1,) = self._transforms(mock_transform_request_cls, "aaa-111")
        mock_temporal.cancel_transform_request.return_value = False

        with client.application.app_context():
            resp = client.post(self.URL, headers=self.fake_header())

        assert resp.json["canceled"] == ["aaa-111"]
        assert t1.status == TransformStatus.canceled

    def test_temporal_error_skips_that_request(
        self, client, mock_temporal, mock_transform_request_cls
    ):
        t1, t2 = self._transforms(mock_transform_request_cls, "aaa-111", "bbb-222")
        mock_temporal.cancel_transform_request.side_effect = [
            RuntimeError("unreachable"),
            True,
        ]

        with client.application.app_context():
            resp = client.post(self.URL, headers=self.fake_header())

        assert resp.status_code == 200
        assert resp.json["canceled"] == ["bbb-222"]
        assert t1.status == TransformStatus.running
        assert t1.finish_time is None
        assert t2.status == TransformStatus.canceled

    def test_auth_enabled_queries_by_user(
        self, client, mock_requesting_user, mock_transform_request_cls
    ):
        self._transforms(mock_transform_request_cls)
        with client.application.app_context():
            client.post(self.URL, headers=self.fake_header())

        mock_transform_request_cls.active_user_transformations.assert_called_once_with(
            mock_requesting_user
        )

    def test_auth_disabled(
        self, mock_jwt_extended, mock_requesting_user, mock_transform_request_cls
    ):
        client = self._test_client(extra_config={"ENABLE_AUTH": False})
        self._transforms(mock_transform_request_cls)
        with client.application.app_context():
            response = client.post(self.URL, headers=self.fake_header())
            assert response.status_code == 400

    def test_no_user_found(
        self,
        mock_jwt_extended,
        mock_requesting_user,
        mock_transform_request_cls,
        mocker,
    ):
        mocker.patch.object(ServiceXResource, "get_requesting_user", return_value=None)
        client = self._test_client(extra_config={"ENABLE_AUTH": True})
        self._transforms(mock_transform_request_cls)
        with client.application.app_context():
            resp = client.post(self.URL, headers=self.fake_header())
        assert resp.status_code == 400
        assert resp.json["message"] == "No user found"
