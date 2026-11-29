# Copyright (c) 2019, IRIS-HEP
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
import base64
import zipfile
from types import SimpleNamespace

import pytest
from kubernetes.client.exceptions import ApiException

from servicex_app.transformer_manager import TransformerManager
from servicex_app_test.resource_test_base import ResourceTestBase


class TestTransformerManager(ResourceTestBase):

    @pytest.fixture
    def mock_kubernetes(self, mocker):
        mock_kubernetes = mocker.Mock(name="mock_kubernetes")
        mocker.patch("servicex_app.transformer_manager.kubernetes", mock_kubernetes)
        mocker.patch("servicex_app.transformer_manager.client", mock_kubernetes.client)
        return mock_kubernetes

    def test_init_external_kubernetes(self, mock_kubernetes):
        TransformerManager("external-kubernetes")
        mock_kubernetes.config.load_kube_config.assert_called()

    def test_init_internal_kubernetes(self, mock_kubernetes):
        TransformerManager("internal-kubernetes")
        mock_kubernetes.config.load_incluster_config.assert_called()

    def test_init_invalid_config(self, mock_kubernetes):
        with pytest.raises(ValueError):
            TransformerManager("foo")
            mock_kubernetes.config.load_incluster_config.assert_not_called()
            mock_kubernetes.config.load_kube_config.assert_not_called()

    def test_create_configmap_from_zip(self, mocker):
        import kubernetes

        mocker.patch.object(kubernetes.config, "load_kube_config")
        mock_api = mocker.MagicMock(kubernetes.client.CoreV1Api)
        mocker.patch.object(kubernetes.client, "CoreV1Api", return_value=mock_api)

        mock_create_namespaced_config_map = mocker.Mock()
        mock_api.create_namespaced_config_map = mock_create_namespaced_config_map

        transformer = TransformerManager("external-kubernetes")
        mock_zip = mocker.MagicMock(zipfile.ZipFile)
        mock_zip_ext = mocker.Mock()
        mock_zip_ext.filename = "foo.sh"
        mock_zip.filelist = [mock_zip_ext]
        mock_open = mocker.Mock()
        mock_open.read = mocker.Mock(return_value=b"hi there")
        mock_zip.open = mocker.Mock(return_value=mock_open)

        transformer.create_configmap_from_zip(mock_zip, "my-request", "servicex")

        mock_create_namespaced_config_map.assert_called()
        calls = mock_create_namespaced_config_map.call_args
        "foo.sh" in calls[1]["body"].binary_data.keys()
        assert calls[1]["body"].binary_data["foo.sh"] == base64.b64encode(
            b"hi there"
        ).decode("ascii")
        assert calls[1]["namespace"] == "servicex"
        assert calls[1]["body"].metadata.name == "my-request-generated-source"

    @staticmethod
    def _job(active):
        return SimpleNamespace(status=SimpleNamespace(active=active))

    def test_get_worker_count(self, mocker, mock_kubernetes):
        mock_api = mock_kubernetes.client.BatchV1Api.return_value
        mock_api.list_namespaced_job.return_value = SimpleNamespace(
            items=[self._job(1), self._job(None), self._job(1)]
        )
        transformer_manager = TransformerManager("external-kubernetes")
        transformer_manager.persistent_volume_claim_exists = mocker.Mock(
            return_value=True
        )
        client = self._test_client(transformation_manager=transformer_manager)

        with client.application.app_context():
            assert transformer_manager.get_worker_count("1234") == 2

        mock_api.list_namespaced_job.assert_called_once_with(
            "my-ws", label_selector="servicex/request-id=1234"
        )

    def test_get_worker_count_no_jobs(self, mocker, mock_kubernetes):
        mock_api = mock_kubernetes.client.BatchV1Api.return_value
        mock_api.list_namespaced_job.return_value = SimpleNamespace(items=[])
        transformer_manager = TransformerManager("external-kubernetes")
        transformer_manager.persistent_volume_claim_exists = mocker.Mock(
            return_value=True
        )
        client = self._test_client(transformation_manager=transformer_manager)

        with client.application.app_context():
            assert transformer_manager.get_worker_count("1234") is None

    def test_persistent_claim_exists(self, mock_kubernetes, mocker):
        mock_coreV1 = mocker.Mock()
        mock_kubernetes.client.CoreV1Api = mocker.Mock(return_value=mock_coreV1)

        mock_persistent_volume_claims = SimpleNamespace()
        mock_persistent_volume_claims.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="foo"),
                status=SimpleNamespace(phase="Bound"),
            ),
            SimpleNamespace(
                metadata=SimpleNamespace(name="bar"),
                status=SimpleNamespace(phase="Unbound"),
            ),
        ]
        mock_coreV1.list_namespaced_persistent_volume_claim = mocker.Mock(
            return_value=mock_persistent_volume_claims
        )

        test_transformer_manager = TransformerManager("external-kubernetes")

        assert test_transformer_manager.persistent_volume_claim_exists("foo", "my-ns")
        mock_coreV1.list_namespaced_persistent_volume_claim.assert_called_with(
            namespace="my-ns", watch=False
        )
        assert not test_transformer_manager.persistent_volume_claim_exists(
            "bar", "my-ns"
        )
        assert not test_transformer_manager.persistent_volume_claim_exists(
            "baz", "my-ns"
        )

    def test_die_when_claim_missing(self, mocker, mock_kubernetes):
        transformer_manager = TransformerManager("external-kubernetes")
        transformer_manager.persistent_volume_claim_exists = mocker.Mock(
            return_value=False
        )

        mock_exit = mocker.Mock()
        mocker.patch("servicex_app.sys.exit", mock_exit)

        client = self._test_client(transformation_manager=transformer_manager)

        with client.application.app_context():
            mock_exit.assert_called_with(-1)

    def test_get_all_configmaps(self, mocker, mock_kubernetes):
        mock_api = mock_kubernetes.client.CoreV1Api.return_value
        mock_configmap_list = mocker.MagicMock(name="mock_deployment_list")
        mock_api.list_namespaced_config_map.return_value = mock_configmap_list
        mock_configmap = mocker.MagicMock(name="mock_deployment")
        mock_configmap.metadata.name = "abc-generated-source"
        mock_configmap_2 = mocker.MagicMock(name="mock_deployment")
        mock_configmap_2.metadata.name = "servicex-config"
        mock_configmap_list.items = [mock_configmap, mock_configmap_2]

        transformer_manager = TransformerManager("external-kubernetes")
        transformer_manager.persistent_volume_claim_exists = mocker.Mock(
            return_value=True
        )

        client = self._test_client(transformation_manager=transformer_manager)

        with client.application.app_context():
            configmaps = transformer_manager.get_all_transformer_configmaps()
            assert configmaps == [mock_configmap]

    def test_delete_configmap(self, mock_kubernetes):
        mock_api = mock_kubernetes.client.CoreV1Api.return_value
        TransformerManager.delete_configmap("abc-generated-source", "my-ws")
        mock_api.delete_namespaced_config_map.assert_called_once_with(
            "abc-generated-source", "my-ws"
        )

    def test_delete_configmap_already_gone(self, mock_kubernetes):
        mock_api = mock_kubernetes.client.CoreV1Api.return_value
        mock_api.delete_namespaced_config_map.side_effect = ApiException(status=404)
        TransformerManager.delete_configmap("abc-generated-source", "my-ws")

    def test_delete_configmap_other_error(self, mock_kubernetes):
        mock_api = mock_kubernetes.client.CoreV1Api.return_value
        mock_api.delete_namespaced_config_map.side_effect = ApiException(status=403)
        with pytest.raises(ApiException):
            TransformerManager.delete_configmap("abc-generated-source", "my-ws")
