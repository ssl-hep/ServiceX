from unittest.mock import MagicMock

from pytest import fixture

from servicex_app_test.resource_test_base import ResourceTestBase


class TestDeploymentStatus(ResourceTestBase):
    module = "servicex_app.resources.transformation.deployment"

    @fixture
    def mock_transform_manager(self, mocker) -> MagicMock:
        mock_transform_manager = mocker.MagicMock()
        mock_transform_manager.get_worker_count.return_value = 0
        return mock_transform_manager

    def test_deployment_status(self, mock_transform_manager):
        mock_transform_manager.get_worker_count.return_value = 3

        client = self._test_client(transformation_manager=mock_transform_manager)
        response = client.get("/servicex/transformation/1234/deployment-status")
        assert response.status_code == 200
        assert response.json == {"replicas": 3}
        mock_transform_manager.get_worker_count.assert_called_once_with("1234")

    def test_deployment_status_no_pilots_yet(self, mock_transform_manager):
        client = self._test_client(transformation_manager=mock_transform_manager)
        response = client.get("/servicex/transformation/1234/deployment-status")
        assert response.status_code == 200
        assert response.json == {"replicas": 0}
