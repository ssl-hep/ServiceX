from datetime import datetime, timedelta

import pytest

from servicex_app.models import (
    Dataset,
    DatasetFile,
    DatasetStatus,
    LogMessage,
    TransformationResult,
    TransformStatus,
    db,
)
from servicex_app.web.file_activity import ATTEMPT, SAMPLE

from .web_test_base import WebTestBase

URL = "/transformation-request/1234/activity"
DATA = URL + "/data"


class TestFileActivity(WebTestBase):
    @pytest.fixture(autouse=True)
    def allowed_images(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_IMAGE_PREFIXES", "[]")

    @pytest.fixture
    def job(self, client):
        client.application.config["TRANSFORMER_VECTOR_ENABLED"] = True
        with client.application.app_context():
            dataset = Dataset(
                id=1,
                name="test",
                last_used=datetime.utcnow(),
                lookup_status=DatasetStatus.complete,
                did_finder="rucio",
            )
            req = self._test_transformation_req(
                did_id=1,
                status=TransformStatus.running,
                submitted_by=42,
                result_format="parquet",
                result_destination="object-store",
            )
            db.session.add_all([dataset, req])
            db.session.add_all(
                DatasetFile(id=i, dataset_id=1, paths=f"root://a/data/{i}.root?secret")
                for i in range(1, 28)
            )
            db.session.commit()
            yield req

    @staticmethod
    def event(job, file, age, message, **extra):
        db.session.add(
            LogMessage(
                id=f"{file}-{age}",
                request_id=job.request_id,
                component="transformer_sidecar",
                timestamp=datetime.utcnow() - timedelta(seconds=age),
                message=message,
                extra=dict(file_id=file, **extra),
            )
        )
        db.session.commit()

    def test_live(self, client, job):
        self.event(job, 1, 50, ATTEMPT, input_path="root://first/path/file")
        self.event(
            job,
            "1",
            25,
            ATTEMPT,
            input_path="root://cache//root://me:secret@second/path/file?secret",
        )
        self.event(job, 1, 2, SAMPLE, port=1094, rx_bps=300, place={"site": "Chicago"})
        self.event(job, 2, 80, SAMPLE, port=443, rx_bps=123)
        self.event(job, 3, 10, "Uploading file to object store.")
        response = client.get(DATA)
        assert response.cache_control.no_store
        assert b"secret" not in response.data
        data = response.json
        assert data["counts"] == {
            "transfer": 1,
            "transform": 1,
            "storing": 1,
            "queued": 24,
        }
        (first,) = client.get(DATA + "?stage=transfer").json["files"]
        (second,) = client.get(DATA + "?stage=transform").json["files"]
        assert first["attempts"] == ["first", "second"]
        assert first["site"] == "Chicago"
        assert first["cache"] == "cache"
        assert first["name"] == "file"
        assert first["rate"] == 300
        assert second["rate"] is None
        assert len(client.get(DATA + "?page=2").json["files"]) == 2
        assert client.get(URL).status_code == 200

    def test_stage_summary(self, client, job):
        self.event(job, 1, 1, ATTEMPT, input_path="root://site/private.root")
        page = client.get("/transformation-request/1234")
        assert b'id="stage-pie"' in page.data
        summary = client.get(DATA + "?summary=1").json
        assert summary["counts"] == {"opening": 1, "queued": 26}
        assert summary["files"] == job.files
        assert "page" not in summary
        assert summary["finished"] is False

    def test_lookup_and_workers_overlap(self, client, job):
        job.status = TransformStatus.pending_lookup
        db.session.commit()
        assert client.get(DATA).json["counts"] == {"lookup": 27}
        job.status = TransformStatus.lookup
        self.event(job, 1, 1, SAMPLE, rx_bps=0, port=1094)
        self.event(job, 2, 1, SAMPLE, rx_bps=200, port=1094)
        summary = client.get(
            DATA + "?summary=1", base_url="https://servicex.af.uchicago.edu"
        ).json
        assert summary["lookup"] == "active"
        assert summary["site"] == "UChicago"
        assert summary["counts"] == {"transform": 1, "transfer": 1, "queued": 25}

    def test_worker_stages(self, client, job):
        for i, message in enumerate(
            [
                "got transform request.",
                ATTEMPT,
                "Worker started transformation.",
                "Science container completed with status success.",
                "Worker converting output.",
                "Uploading file to object store.",
                "Worker recording result.",
                "Science container completed with status failure.",
            ],
            1,
        ):
            self.event(job, i, i, message)
        client.application.config["TRANSFORMER_VECTOR_ENABLED"] = False
        data = client.get(DATA).json
        assert data["counts"] == {
            "starting": 1,
            "opening": 1,
            "transform": 1,
            "writing": 1,
            "converting": 1,
            "storing": 1,
            "saving": 1,
            "retry": 1,
            "unknown": 19,
        }
        assert data["lookup"] == "complete"
        assert data["site"] == "ServiceX"

    def test_results_win(self, client, job):
        self.event(job, 1, 1, ATTEMPT, input_path="https://one/file")
        for file, status in enumerate(["success", "failure"], 1):
            db.session.add(
                TransformationResult(
                    request_id=job.request_id,
                    file_id=file,
                    transform_status=status,
                    file_path="root://host/name",
                )
            )
        self.event(job, 3, 2, SAMPLE, port=1094, rx_bps=300)
        job.status = TransformStatus.canceled
        db.session.commit()
        data = client.get(DATA).json
        assert data["finished"]
        assert data["counts"] == {"done": 1, "failed": 1, "stopped": 25}
        assert all(f["rate"] is None for f in data["files"])

    def test_access(self, client, job):
        client.application.config["ENABLE_AUTH"] = True
        assert client.get(DATA).status_code == 302
        with client.session_transaction() as session:
            session.update(is_authenticated=True, user_id=17)
        assert client.get(URL).status_code == client.get(DATA).status_code == 404
        with client.session_transaction() as session:
            session.update(user_id=42)
        assert client.get(DATA).status_code == 200
        with client.session_transaction() as session:
            session.update(user_id=17, admin=True)
        assert client.get(DATA).status_code == 200
