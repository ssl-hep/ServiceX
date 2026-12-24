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
from datetime import datetime, timezone
from unittest.mock import ANY

from pytest import fixture
import pytest
from pytest import MonkeyPatch
import json

from servicex_app.resources.transformation.submit import _validate_custom_docker_image
from servicex_app.code_gen_adapter import CodeGenAdapter
from servicex_app.dataset_manager import DatasetManager
from servicex_app.models import Dataset
from servicex_app.models import TransformRequest, DatasetStatus, TransformStatus
from servicex_app.object_store_manager import ObjectStoreManager
from servicex_app.temporal_adaptor import TemporalAdaptor
from servicex_app_test.resource_test_base import ResourceTestBase


class TestSubmitTransformationRequest(ResourceTestBase):
    @staticmethod
    def _generate_transformation_request(**kwargs):
        request = {
            "did": "123-45-678",
            "selection": "test-string",
            "result-destination": "object-store",
            "result-format": "root-file",
            "workers": 10,
            "codegen": "atlasxaod",
        }
        request.update(kwargs)
        return request

    @fixture
    def mock_dataset_manager_from_did(self, mocker):
        dm = mocker.Mock()
        dm.dataset = Dataset(
            name="rucio://123-45-678",
            did_finder="rucio",
            lookup_status=DatasetStatus.looking,
            last_used=datetime.now(tz=timezone.utc),
            last_updated=datetime.fromtimestamp(0),
        )

        dm.name = "rucio://123-45-678"
        dm.id = 42

        mock_from_did = mocker.patch.object(DatasetManager, "from_did", return_value=dm)
        return mock_from_did

    @fixture
    def file_list(self):
        return ["root://eospublic.cern.ch/1.root", "root://eospublic.cern.ch/2.root"]

    @fixture
    def mock_dataset_manager_from_files(self, mocker, file_list):
        hash = DatasetManager.file_list_hash(file_list)
        dm = mocker.Mock()
        dm.dataset = Dataset(
            name=hash,
            did_finder="user",
            lookup_status=DatasetStatus.complete,
            last_used=datetime.now(tz=timezone.utc),
            last_updated=datetime.fromtimestamp(0),
        )

        dm.name = hash
        dm.id = 43

        mock_from_file_list = mocker.patch.object(
            DatasetManager, "from_file_list", return_value=dm
        )
        return mock_from_file_list

    @fixture
    def mock_codegen(self, mocker):
        mock_code_gen = mocker.MagicMock(CodeGenAdapter)
        mock_code_gen.generate_code_for_selection.return_value = (
            "my-cm",
            "sslhep/func_adl:latest",
            "bash",
            "echo",
        )
        return mock_code_gen

    @fixture
    def mock_temporal(self, mocker):
        temporal = mocker.MagicMock(TemporalAdaptor)
        temporal.start_transform_request.return_value = "run-123"
        return temporal

    def test_submit_transformation_request_bad(self, client):
        resp = client.post("/servicex/transformation", json={"timestamp": "20190101"})
        assert resp.status_code == 400

    def test_submit_transformation_bad_result_dest(self, client):
        request = self._generate_transformation_request()
        request["result-destination"] = "foo"
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 400

    def test_submit_transformation_bad_wrong_dest_for_format(self, client):
        request = self._generate_transformation_request()
        request["result-format"] = "root-file"
        request["result-destination"] = "minio"
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "config, destination, accepted",
        [
            ({}, "volume", True),
            ({"WORKER_BACKEND": "htcondor"}, "volume", False),
            (
                {"WORKER_BACKEND": "htcondor", "HTCONDOR_RESULTS_DIR": "/home/me"},
                "volume",
                True,
            ),
            (
                {"WORKER_BACKEND": "htcondor", "OBJECT_STORE_ENABLED": True},
                "object-store",
                True,
            ),
            (
                {"WORKER_BACKEND": "htcondor", "OBJECT_STORE_ENABLED": False},
                "object-store",
                False,
            ),
        ],
    )
    def test_submit_transformation_destination_the_backend_cannot_write(
        self,
        mocker,
        mock_dataset_manager_from_did,
        mock_codegen,
        mock_app_version,
        mock_temporal,
        config,
        destination,
        accepted,
    ):
        client = self._test_client(
            extra_config=config,
            code_gen_service=mock_codegen,
            temporal_adaptor=mock_temporal,
            object_store=mocker.MagicMock(ObjectStoreManager),
        )
        with client.application.app_context():
            response = client.post(
                "/servicex/transformation",
                json=self._generate_transformation_request(
                    **{"result-destination": destination}
                ),
                headers=self.fake_header(),
            )
        assert response.status_code == (200 if accepted else 400)
        # Refused before any code is generated
        assert mock_codegen.generate_code_for_selection.called == accepted

    def test_submit_transformation_bad_result_format(self, client):
        request = self._generate_transformation_request()
        request["result-format"] = "foo"
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 400

    def test_submit_transformation_bad_did_scheme(self, mock_codegen):
        client = self._test_client(
            code_gen_service=mock_codegen,
        )

        request = self._generate_transformation_request(did="foobar://my-did")
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 400
        assert "DID scheme is not supported" in response.json["message"]

    def test_submit_transformation_bad_code_gen_image(self, client):
        request = self._generate_transformation_request(codegen="foo")
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 500
        assert (
            "Invalid Codegen Image Passed in Request: foo" in response.json["message"]
        )

    def test_submit_transformation(
        self,
        mock_dataset_manager_from_did,
        mock_codegen,
        mock_app_version,
        mock_temporal,
    ):
        """A fresh DID: submit marks the lookup started and starts the request
        workflow, whose DatasetLookupWorkflow runs the lookup."""
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )
        dataset_manager = mock_dataset_manager_from_did.return_value
        dataset_manager.is_lookup_required = True

        with client.application.app_context():
            request = self._generate_transformation_request()

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.did == "rucio://123-45-678"
            assert saved_obj.did_id == 42
            assert saved_obj.finish_time is None
            assert saved_obj.request_id == request_id
            assert saved_obj.title is None
            assert saved_obj.selection == "test-string"
            assert saved_obj.workers == 10
            assert saved_obj.result_destination == "object-store"
            assert saved_obj.app_version == "3.14.15"
            assert (
                saved_obj.code_gen_image
                == "sslhep/servicex_code_gen_func_adl_xaod:develop"
            )
            assert saved_obj.status == TransformStatus.lookup

            mock_dataset_manager_from_did.assert_called_with(
                ANY, db=ANY, extras={"request_id": request_id}, logger=ANY
            )
            assert (
                mock_dataset_manager_from_did.call_args[0][0].full_did
                == "rucio://123-45-678"
            )
            dataset_manager.mark_lookup_started.assert_called_once_with()
            mock_temporal.start_transform_request.assert_called_once_with(
                saved_obj, "rucio", 5
            )

    def test_submit_transformation_default_scheme(
        self,
        mock_dataset_manager_from_did,
        mock_codegen,
        mock_app_version,
        mock_temporal,
    ):
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )
        mock_dataset_manager_from_did.name = ""
        with client.application.app_context():
            request = self._generate_transformation_request()
            request["did"] = "123-45-678"  # No scheme

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj

            mock_dataset_manager_from_did.assert_called_with(
                ANY, db=ANY, extras={"request_id": request_id}, logger=ANY
            )
            assert (
                mock_dataset_manager_from_did.call_args[0][0].full_did
                == "rucio://123-45-678"
            )
            mock_temporal.start_transform_request.assert_called_once_with(
                saved_obj, "rucio", 5
            )

    def test_submit_transformation_existing_dataset(
        self, mock_dataset_manager_from_did, mock_codegen, mock_temporal
    ):
        """The request workflow dispatches a cached dataset's files; submit only
        marks the request running."""
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )
        dataset_manager = mock_dataset_manager_from_did.return_value
        dataset_manager.is_lookup_required = False
        dataset_manager.is_complete = True

        with client.application.app_context():
            response = client.post(
                "/servicex/transformation",
                json=self._generate_transformation_request(),
                headers=self.fake_header(),
            )
            assert response.status_code == 200
            saved_obj = TransformRequest.lookup(response.json["request_id"])
            assert saved_obj.status == TransformStatus.running
            assert saved_obj.files == 0

            dataset_manager.mark_lookup_started.assert_not_called()
            mock_temporal.start_transform_request.assert_called_once_with(
                saved_obj, "rucio", 5
            )

    def test_submit_transformation_incomplete_existing_dataset(
        self,
        mock_dataset_manager_from_did,
        mock_codegen,
        mock_app_version,
        mock_temporal,
    ):
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )

        with client.application.app_context():
            request = self._generate_transformation_request()
            request["did"] = "123-45-678"  # No scheme
            mock_dataset_manager_from_did.return_value.is_lookup_required = False
            mock_dataset_manager_from_did.return_value.is_complete = False
            mock_dataset_manager_from_did.return_value.dataset.id = 256

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.did == "rucio://123-45-678"
            assert saved_obj.did_id == 42
            assert saved_obj.status == TransformStatus.pending_lookup

            mock_dataset_manager_from_did.return_value.mark_lookup_started.assert_not_called()
            mock_temporal.start_transform_request.assert_called_once_with(
                saved_obj, "rucio", 5
            )

    def test_submit_transformation_with_root_file(
        self,
        mock_code_gen_service,
        mock_dataset_manager_from_did,
        mock_app_version,
    ):
        mock_code_gen_service.generate_code_for_selection.return_value = (
            "my-cm",
            "sslhep/func_adl:latest",
            "scala",
            "echo",
        )

        client = self._test_client(code_gen_service=mock_code_gen_service)
        with client.application.app_context():
            request = self._generate_transformation_request()

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )

            assert response.status_code == 200
            request_id = response.json["request_id"]

            mock_dataset_manager_from_did.assert_called_with(
                ANY, db=ANY, extras={"request_id": request_id}, logger=ANY
            )
            assert (
                mock_dataset_manager_from_did.call_args[0][0].full_did
                == "rucio://123-45-678"
            )

    def test_submit_transformation_file_list(
        self,
        mock_dataset_manager_from_files,
        mock_codegen,
        file_list,
        mock_app_version,
        mock_temporal,
    ):
        """A file list is a dataset that is complete on arrival."""
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )

        with client.application.app_context():
            request = self._generate_transformation_request()
            request["did"] = None
            request["file-list"] = file_list

            dataset_manager = mock_dataset_manager_from_files.return_value
            dataset_manager.is_lookup_required = False
            dataset_manager.is_complete = True

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            submitted_request = TransformRequest.lookup(request_id)
            assert submitted_request.status == TransformStatus.running
            mock_dataset_manager_from_files.assert_called_with(
                file_list, db=ANY, extras={"request_id": request_id}, logger=ANY
            )
            dataset_manager.mark_lookup_started.assert_not_called()
            mock_temporal.start_transform_request.assert_called_once_with(
                submitted_request, "user", 5
            )

    def test_submit_cached_file_list_with_real_dataset_manager(
        self, mock_codegen, mock_temporal, file_list
    ):
        """With a real DatasetManager, a file list submits straight to running and
        leaves requests.files for the workflow to fill in."""
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )

        with client.application.app_context():
            response = client.post(
                "/servicex/transformation",
                json=self._generate_transformation_request(
                    did=None, **{"file-list": file_list}
                ),
                headers=self.fake_header(),
            )
            assert response.status_code == 200
            saved_obj = TransformRequest.lookup(response.json["request_id"])
            assert saved_obj.status == TransformStatus.running
            assert saved_obj.files == 0
            mock_temporal.start_transform_request.assert_called_once_with(
                saved_obj, "user", 5
            )

    def test_submit_transformation_workflow_start_fails(
        self, mocker, mock_dataset_manager_from_did, mock_codegen
    ):
        mock_temporal = mocker.MagicMock(TemporalAdaptor)
        mock_temporal.start_transform_request.side_effect = RuntimeError(
            "temporal down"
        )
        client = self._test_client(
            code_gen_service=mock_codegen, temporal_adaptor=mock_temporal
        )

        with client.application.app_context():
            response = client.post(
                "/servicex/transformation",
                json=self._generate_transformation_request(),
                headers=self.fake_header(),
            )
            assert response.status_code == 500
            assert "temporal down" in response.json["message"]

    def test_submit_transformation_request_no_docker_check(
        self,
        mocker,
        mock_docker_repo_adapter,
        mock_dataset_manager_from_did,
        mock_codegen,
    ):
        mock_docker_repo_adapter.check_image_exists = mocker.Mock(return_value=False)
        client = self._test_client(
            extra_config={"TRANSFORMER_VALIDATE_DOCKER_IMAGE": False},
            docker_repo_adapter=mock_docker_repo_adapter,
            code_gen_service=mock_codegen,
        )
        with client.application.app_context():
            request = self._generate_transformation_request()
            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            mock_docker_repo_adapter.check_image_exists.assert_not_called()

    def test_submit_transformation_with_root_file_selection_error(
        self, mocker, mock_code_gen_service, mock_dataset_manager_from_did
    ):
        mock_code_gen_service.generate_code_for_selection = mocker.Mock(
            side_effect=ValueError("This is the error message")
        )
        client = self._test_client(code_gen_service=mock_code_gen_service)
        with client.application.app_context():
            request = self._generate_transformation_request()
            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 500

    def test_submit_transformation_missing_dataset_source(self, mock_codegen):
        client = self._test_client(code_gen_service=mock_codegen)
        request = self._generate_transformation_request()
        request["did"] = None
        request["file-list"] = []
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 400

    def test_submit_transformation_duplicate_dataset_source(self, mock_codegen):
        client = self._test_client(code_gen_service=mock_codegen)
        request = self._generate_transformation_request()
        request["did"] = "This did"
        request["file-list"] = ["file1.root", "file2.root"]
        response = client.post("/servicex/transformation", json=request)
        assert response.status_code == 400

    def test_submit_transformation_with_object_store(
        self, mocker, mock_dataset_manager_from_did, mock_codegen
    ):
        local_config = {
            "OBJECT_STORE_ENABLED": True,
            "MINIO_URL": "localhost:9000",
            "MINIO_ACCESS_KEY": "miniouser",
            "MINIO_SECRET_KEY": "leftfoot1",
        }
        mock_object_store = mocker.MagicMock(ObjectStoreManager)
        client = self._test_client(
            extra_config=local_config,
            object_store=mock_object_store,
            code_gen_service=mock_codegen,
        )
        with client.application.app_context():
            request = self._generate_transformation_request(
                **{"result-destination": "object-store", "result-format": "parquet"}
            )

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]

            mock_object_store.create_bucket.assert_called_with(request_id)
            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.result_destination == "object-store"
            assert saved_obj.result_format == "parquet"

    def test_submit_transformation_default_image(
        self, mocker, mock_codegen, mock_dataset_manager_from_did
    ):
        client = self._test_client(code_gen_service=mock_codegen)
        with client.application.app_context():
            request = self._generate_transformation_request(
                **{
                    "result-destination": "object-store",
                    "result-format": "parquet",
                    "selection": "(great (LISP is))",
                }
            )

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]

            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.image == "sslhep/func_adl:latest"

    def test_submit_transformation_provided_image_ignored(
        self, mocker, mock_codegen, mock_dataset_manager_from_did
    ):
        client = self._test_client(code_gen_service=mock_codegen)
        with client.application.app_context():
            request = self._generate_transformation_request(
                **{
                    "result-destination": "object-store",
                    "result-format": "parquet",
                    "selection": "(great (LISP is))",
                    "image": "my-image:latest",
                }
            )

            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]

            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.image == "sslhep/func_adl:latest"

    def test_submit_transformation_auth_enabled(
        self,
        mock_jwt_extended,
        mock_requesting_user,
        mock_dataset_manager_from_did,
        mock_codegen,
    ):
        client = self._test_client(
            extra_config={"ENABLE_AUTH": True}, code_gen_service=mock_codegen
        )
        with client.application.app_context():
            response = client.post(
                "/servicex/transformation",
                json=self._generate_transformation_request(),
                headers=self.fake_header(),
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]

            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.submitted_by == mock_requesting_user.id

    def test_submit_transformation_with_title(
        self, mock_dataset_manager_from_did, mock_codegen
    ):
        client = self._test_client(code_gen_service=mock_codegen)
        with client.application.app_context():
            title = "Things Fall Apart"
            request = self._generate_transformation_request(title=title)
            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.title == title

    def test_submit_transformation_with_custom_image_docker_io(
        self, mocker, mock_dataset_manager_from_did
    ):
        """Test custom docker image with docker.io registry in selection"""
        image = "sslhep/servicex_science_image_topcp:2.17.0"

        mock_code_gen = mocker.MagicMock(CodeGenAdapter)

        def _side_effect(selection_string, request_id, user_codegen_name):
            selection = json.loads(selection_string)
            selection_image = selection["image"]

            return (
                "my-code-gen",
                selection_image,
                "bash",
                "echo",
            )

        mock_code_gen.generate_code_for_selection.side_effect = _side_effect

        # Need to allow docker.io/sslhep/ prefix since the code generator returns that
        client = self._test_client(
            code_gen_service=mock_code_gen,
            allowed_image_prefixes='["sslhep/", "docker.io/sslhep/"]',
        )
        with client.application.app_context():
            request = self._generate_transformation_request(
                selection=json.dumps({"image": image}),
            )
            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            saved_obj = TransformRequest.lookup(request_id)
            assert saved_obj
            assert saved_obj.image == image

    def test_submit_transformation_logs_client_version(
        self, mocker, mock_dataset_manager_from_did, mock_codegen
    ):
        client = self._test_client(code_gen_service=mock_codegen)
        mock_info = mocker.patch.object(client.application.logger, "info")
        with client.application.app_context():
            request = self._generate_transformation_request(
                **{"client-version": "3.0.1"}
            )
            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            mock_info.assert_any_call(
                "Transformation submitted with client version: 3.0.1",
                extra={"request_id": request_id},
            )

    def test_submit_transformation_logs_unknown_client_version(
        self, mocker, mock_dataset_manager_from_did, mock_codegen
    ):
        client = self._test_client(code_gen_service=mock_codegen)
        mock_info = mocker.patch.object(client.application.logger, "info")
        with client.application.app_context():
            request = self._generate_transformation_request()
            response = client.post(
                "/servicex/transformation", json=request, headers=self.fake_header()
            )
            assert response.status_code == 200
            request_id = response.json["request_id"]
            mock_info.assert_any_call(
                "Transformation submitted with client version: unknown",
                extra={"request_id": request_id},
            )


class TestValidateCustomDockerImage:
    """Tests for the validate_custom_docker_image function"""

    def test_validate_with_matching_prefix(self, monkeypatch: MonkeyPatch):
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["sslhep/servicex_science_image_topcp:"]',
        )
        result = _validate_custom_docker_image(
            "sslhep/servicex_science_image_topcp:2.17.0"
        )
        assert result is True

    def test_validate_with_multiple_prefixes(self, monkeypatch: MonkeyPatch):
        """Test validation with multiple allowed prefixes"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["sslhep/custom:", "sslhep/servicex_science_image:"]',
        )
        assert (
            _validate_custom_docker_image("sslhep/servicex_science_image:latest")
            is True
        )
        assert _validate_custom_docker_image("sslhep/custom:v1") is True

    def test_validate_with_no_matching_prefix(self, monkeypatch: MonkeyPatch):
        """Test validation fails when image doesn't match any allowed prefix"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["sslhep/servicex_science_image_topcp:"]',
        )
        with pytest.raises(ValueError, match="does not match any allowed prefix"):
            _validate_custom_docker_image("unauthorized/image:latest")

    def test_validate_with_no_env_variable(self, monkeypatch: MonkeyPatch):
        """Test validation fails when ALLOWED_IMAGE_PREFIXES is not set"""
        monkeypatch.delenv("ALLOWED_IMAGE_PREFIXES", raising=False)
        with pytest.raises(ValueError, match="improperly configured"):
            _validate_custom_docker_image("sslhep/servicex_science_image_topcp:2.17.0")

    def test_validate_with_invalid_json(self, monkeypatch: MonkeyPatch):
        """Test validation fails with invalid JSON in env variable"""
        monkeypatch.setenv("ALLOWED_IMAGE_PREFIXES", "not-valid-json")
        with pytest.raises(ValueError, match="improperly configured"):
            _validate_custom_docker_image("sslhep/servicex_science_image_topcp:2.17.0")

    def test_validate_with_empty_list(self, monkeypatch: MonkeyPatch):
        """Test validation fails when allowed list is empty"""
        monkeypatch.setenv("ALLOWED_IMAGE_PREFIXES", "[]")
        with pytest.raises(ValueError, match="does not match any allowed prefix"):
            _validate_custom_docker_image("sslhep/servicex_science_image_topcp:2.17.0")

    def test_validate_with_registry_prefix_in_image(self, monkeypatch: MonkeyPatch):
        """Test validation with registry prefix in allowed prefix"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["docker.io/sslhep/servicex_science_image_topcp:"]',
        )
        result = _validate_custom_docker_image(
            "docker.io/sslhep/servicex_science_image_topcp:2.17.0"
        )
        assert result is True

    def test_validate_with_unsupported_registry(self, monkeypatch: MonkeyPatch):
        """Test validation fails when image doesn't match allowed prefixes"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["sslhep/"]',
        )
        with pytest.raises(ValueError, match="does not match any allowed prefix"):
            _validate_custom_docker_image("unsupported-registry.com/image:latest")

    def test_validate_with_port_in_registry(self, monkeypatch: MonkeyPatch):
        """Test validation with registry that has a port number"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["localhost:5000/myapp/"]',
        )
        result = _validate_custom_docker_image("localhost:5000/myapp/service:v1")
        assert result is True

    def test_validate_with_registry_and_port_single_slash(
        self, monkeypatch: MonkeyPatch
    ):
        """Test validation with registry:port and exactly 1 slash"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["localhost:5000/app"]',
        )
        result = _validate_custom_docker_image("localhost:5000/app:v1")
        assert result is True

    def test_validate_with_dotted_registry_single_slash(self, monkeypatch: MonkeyPatch):
        """Test validation with dotted registry and exactly 1 slash"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["registry.io/myimage"]',
        )
        result = _validate_custom_docker_image("registry.io/myimage:latest")
        assert result is True

    def test_validate_image_with_no_slashes(self, monkeypatch: MonkeyPatch):
        """Test validation with simple image name (no slashes, implicit docker.io)"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["nginx", "alpine"]',
        )
        result = _validate_custom_docker_image("nginx:latest")
        assert result is True

    def test_validate_three_component_image(self, monkeypatch: MonkeyPatch):
        """Test validation with three-component image (registry/namespace/repo:tag)"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["gcr.io/myproject/"]',
        )
        result = _validate_custom_docker_image("gcr.io/myproject/app:v1.0")
        assert result is True

    def test_validate_gitlab_registry(self, monkeypatch: MonkeyPatch):
        """Test validation with gitlab-registry.cern.ch prefix"""
        monkeypatch.setenv(
            "ALLOWED_IMAGE_PREFIXES",
            '["sslhep/", "gitlab-registry.cern.ch/"]',
        )
        result = _validate_custom_docker_image(
            "gitlab-registry.cern.ch/user/app:latest"
        )
        assert result is True
