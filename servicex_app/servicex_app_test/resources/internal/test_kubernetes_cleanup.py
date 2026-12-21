# Copyright (c) 2026, IRIS-HEP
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
from datetime import datetime, timezone

from servicex_app import db
from servicex_app.models import Dataset, DatasetStatus, TransformStatus
from servicex_app_test.resource_test_base import ResourceTestBase

CLEANUP_URL = "/servicex/internal/kubernetes-cleanup"
OLD = datetime(2000, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()


def _code_dir(root, name, old=True):
    path = root / name
    (path / "generated").mkdir(parents=True)
    (path / "generated" / "transform_single_file.py").write_text("print('hi')")
    (path / "generated.zip").write_bytes(b"PK")
    if old:
        os.utime(path, (OLD, OLD))
    return path


class TestKubernetesCleanup(ResourceTestBase):
    def _make_request(self, request_id: str, status: TransformStatus) -> None:
        dataset = Dataset(
            name=f"rucio://scope:{request_id}",
            did_finder="rucio",
            lookup_status=DatasetStatus.complete,
            last_used=datetime.now(tz=timezone.utc),
            last_updated=datetime.now(tz=timezone.utc),
        )
        db.session.add(dataset)
        db.session.commit()
        request = self._generate_transform_request()
        request.request_id = request_id
        request.did_id = dataset.id
        request.status = status
        db.session.add(request)
        db.session.commit()

    def test_sweeps_directories_whose_request_is_over(self, tmp_path):
        client = self._test_client(extra_config={"GENERATED_CODE_ROOT": str(tmp_path)})
        with client.application.app_context():
            self._make_request("running-1", TransformStatus.running)
            self._make_request("complete-1", TransformStatus.complete)
            self._make_request("canceled-1", TransformStatus.canceled)

            keep = [
                _code_dir(tmp_path, "running-1"),
                # Too new: its request row may not be committed yet
                _code_dir(tmp_path, "unknown-new", old=False),
                # Not something the code generator writes
                _code_dir(tmp_path, "lost+found"),
            ]
            gone = [
                _code_dir(tmp_path, "complete-1"),
                _code_dir(tmp_path, "canceled-1"),
                _code_dir(tmp_path, "unknown-1"),
                _code_dir(tmp_path, "running-1.tmp-0b2ad0c8-4e0e"),
            ]
            (tmp_path / "stray-file").write_text("not a directory")
            os.utime(tmp_path / "stray-file", (OLD, OLD))

            response = client.post(CLEANUP_URL, json={"maxAge": 24})
            assert response.status_code == 200

        assert all(p.exists() for p in keep)
        assert not any(p.exists() for p in gone)
        assert (tmp_path / "stray-file").exists()

    def test_no_root_configured(self):
        client = self._test_client()
        with client.application.app_context():
            response = client.post(CLEANUP_URL, json={"maxAge": 24})
            assert response.status_code == 200

    def test_missing_root_is_logged_not_raised(self, tmp_path):
        client = self._test_client(
            extra_config={"GENERATED_CODE_ROOT": str(tmp_path / "missing")}
        )
        with client.application.app_context():
            response = client.post(CLEANUP_URL, json={"maxAge": 24})
            assert response.status_code == 200
