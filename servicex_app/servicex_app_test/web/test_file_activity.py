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
from servicex_app.web.file_activity import ATTEMPT, SAMPLE, SUBMITTED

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
                component=(
                    "servicex_app" if message == SUBMITTED else "transformer_sidecar"
                ),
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
            "discovered": 24,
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
        assert summary["counts"] == {"opening": 1, "discovered": 26}
        assert summary["files"] == job.files
        assert "page" not in summary
        assert summary["finished"] is False

    def test_lookup_and_workers_overlap(self, client, job):
        job.dataset.lookup_status = DatasetStatus.looking
        job.status = TransformStatus.pending_lookup
        db.session.commit()
        assert client.get(DATA).json["counts"] == {"lookup": 27}
        job.status = TransformStatus.lookup
        client.application.config["FILE_ACTIVITY_SITE"] = "UChicago"
        self.event(job, 1, 1, SAMPLE, rx_bps=0, port=1094)
        self.event(job, 2, 1, SAMPLE, rx_bps=200, port=1094)
        summary = client.get(
            DATA + "?summary=1", base_url="https://servicex.af.uchicago.edu"
        ).json
        assert summary["lookup"] == "active"
        assert summary["site"] == "UChicago"
        assert summary["counts"] == {"transform": 1, "transfer": 1, "discovered": 25}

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
            "discovered": 19,
        }
        assert data["lookup"] == "complete"
        assert data["site"] == "ServiceX"

    def test_dispatch_evidence_and_history(self, client, job):
        self.event(job, 1, 3, SUBMITTED)
        self.event(job, 2, 1, SUBMITTED)
        self.event(job, 2, 7, ATTEMPT, input_path="root://one/a")
        self.event(job, 2, 6, "Science container completed with status failure.")
        self.event(job, 2, 5, ATTEMPT, input_path="root://two/a")
        self.event(job, 2, 4, "Worker started transformation.")
        self.event(job, 2, 3, SAMPLE, port=1094, rx_bps=2000)
        self.event(job, 2, 2, SAMPLE, port=1094, rx_bps=1000)
        data = client.get(DATA).json
        assert data["counts"] == {"queued": 1, "transfer": 1, "discovered": 25}
        assert data["files"][0]["steps"] == [
            "queued",
            "opening",
            "retry",
            "opening",
            "transform",
            "transfer",
        ]

    def test_host_header_does_not_prove_worker_location(self, client, job):
        job.dataset.lookup_status = DatasetStatus.internal_failure
        db.session.commit()
        data = client.get(DATA, base_url="https://servicex.af.uchicago.edu").json
        assert data["lookup"] == "failed"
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

    def test_dashboard_scope_and_shared_dataset(self, client, job):
        headers = {"X-ServiceX-Overview": "1"}
        client.application.config["ENABLE_AUTH"] = True
        self.event(job, 1, 42, ATTEMPT, input_path="root://old.bnl.gov/a")
        self.event(
            job, 1, 12, ATTEMPT, input_path="root://cache//root://x.cern.ch/a?secret"
        )
        self.event(job, 1, 1, SAMPLE, rx_bps=123, place={"pod": "first"})
        self.event(job, 2, 60, SAMPLE, rx_bps=100)
        self.event(job, 3, 2, SAMPLE, rx_bps=20, place={"pod": "first"})
        db.session.add(
            TransformationResult(
                request_id=job.request_id,
                file_id=3,
                file_path="root://host/a",
                transform_status="failure",
            )
        )
        other = self._test_transformation_req(
            id=2,
            request_id="other-user",
            did_id=1,
            status=TransformStatus.running,
            submitted_by=17,
            result_format="parquet",
            result_destination="object-store",
        )
        db.session.add(other)
        self.event(other, 1, 3, SAMPLE, rx_bps=500, place={"pod": "second"})
        with client.session_transaction() as sess:
            sess.update(is_authenticated=True, user_id=42)
        assert client.get("/global-dashboard", headers=headers).status_code == 401
        response = client.get("/dashboard", headers=headers)
        assert response.cache_control.no_store
        data = response.json
        assert "other-user" not in data["table"]
        assert b"secret" not in response.data
        assert data["statuses"] == {"Running": 1}
        assert data["sites"] == {"CERN": 1}
        assert data["files"] == {
            "failed": 1,
            "transform": 1,
            "transfer": 1,
            "discovered": 24,
        }
        assert data["remaining"] == 26
        assert data["rate"] == 123
        assert data["workers"] == 1
        assert len(data["history"]) == 90
        assert sum(x or 0 for x in data["history"]) == 243
        with client.session_transaction() as sess:
            sess.update(admin=True)
        data = client.get(
            "/global-dashboard?group=site&value=CERN", headers=headers
        ).json
        assert "other-user" not in data["table"] and job.request_id in data["table"]
        assert data["rate"] == 623 and data["workers"] == 2
        assert sum(data["files"].values()) == 54
        assert data["sites"] == {"CERN": 1, "Unknown": 1}
        assert data["files"]["failed"] == 1
        assert data["files"]["discovered"] == 50

    def test_dashboard_all_pages(self, client, job):
        headers = {"X-ServiceX-Overview": "1"}
        for i in range(16):
            db.session.add(
                self._test_transformation_req(
                    id=i + 1,
                    request_id=f"finished-{i}",
                    did_id=1,
                    status=TransformStatus.complete,
                    submitted_by=42,
                    result_format="parquet",
                    result_destination="object-store",
                )
            )
        self.event(job, 2, 5, SAMPLE, rx_bps=0)
        self.event(job, 1, 1000, SAMPLE, rx_bps=1234)
        url = "/global-dashboard"
        data = client.get(url, headers=headers).json
        assert data["statuses"] == {"Complete": 16, "Running": 1}
        assert job.request_id not in data["table"]
        assert data["rate"] == 0 and data["sites"] == {}
        assert [x for x in data["history"] if x is not None] == [0]
        assert data["files"] == {"transform": 2, "discovered": 25}
        assert job.request_id in client.get(url + "?group=file&value=transform").text
        page = client.get(
            url + "?group=status&value=Complete&page=2", headers=headers
        ).json
        assert page["table"].count("data-rid=") == 1
        assert job.request_id not in page["table"]
        assert page["statuses"] == data["statuses"]
        job.status = TransformStatus.complete
        db.session.commit()
        data = client.get(url, headers=headers).json
        assert not data["files"] and data["rate"] is None
        assert 0 in data["history"]

    def test_request_list_search_and_dates(self, client, job):
        job.submit_time = datetime.utcnow().replace(hour=12, minute=0)
        job.title = "Top 100%_Run"
        job.did = "mc23.Physics"
        job.files_failed = 1
        old = self._test_transformation_req(
            id=2,
            request_id="yesterday-job",
            did_id=1,
            status=TransformStatus.running,
            submit_time=job.submit_time - timedelta(days=1),
            title="Top 1000 Run",
            submitted_by=42,
            result_format="parquet",
            result_destination="object-store",
        )
        db.session.add(old)
        db.session.commit()

        def rows(**params):
            response = client.get(
                "/global-dashboard",
                query_string=params,
                headers={"X-ServiceX-Overview": "1"},
            )
            assert response.json["statuses"] == {"Running": 2}
            return response.json["table"]

        assert job.request_id in rows() and old.request_id not in rows()
        assert job.request_id not in rows(date="yesterday")
        assert old.request_id in rows(date="yesterday")
        assert rows(date="week").count("data-rid=") == 2
        assert rows(date="all", q="Top").count("data-rid=") == 2
        assert rows(date="all", q="%_").count("data-rid=") == 1
        for term in ("1234", "MC23.physics", job.request_id[:9], "top 100%"):
            assert job.request_id in rows(q=term)
        assert old.request_id in rows(date="all", q="yesterday-job")
        assert old.request_id not in rows(date="all", failed=1)
        assert job.request_id in rows(status="running", failed=1, q="physics")
        assert job.request_id not in rows(status="complete")

    def test_request_dates_local_midnight(self, client, job):
        # Los Angeles starts daylight saving on March 8, 2026 (23 hours).
        headers = {
            "X-ServiceX-Overview": "1",
            "X-ServiceX-Timezone": "America/Los_Angeles",
        }
        url = "/global-dashboard?date=custom&from=2026-03-08&to=2026-03-08"
        for stamp, expected in [
            (datetime(2026, 3, 8, 7, 59), False),
            (datetime(2026, 3, 8, 8), True),
            (datetime(2026, 3, 9, 6, 59), True),
            (datetime(2026, 3, 9, 7), False),
        ]:
            job.submit_time = stamp
            db.session.commit()
            assert (
                job.request_id in client.get(url, headers=headers).json["table"]
            ) == expected
        assert client.get("/global-dashboard?date=custom").status_code == 400
        assert (
            client.get(
                "/global-dashboard?date=custom&from=2026-03-09&to=2026-03-08"
            ).status_code
            == 400
        )

    def test_failure_evidence_is_per_file_and_attempt(self, client, job):
        for i in range(1, 6):
            db.session.add(
                TransformationResult(
                    request_id=job.request_id,
                    file_id=i,
                    file_path="root://first/path",
                    transform_status="success" if i == 5 else "failure",
                )
            )
            self.event(job, i, 70, ATTEMPT, input_path="root://first/path?secret")
            self.event(job, i, 60, SAMPLE, rx_bps=200)
            self.event(job, i, 50, "Science container completed with status failure.")
        for i in [1, 5]:
            self.event(
                job,
                i,
                40,
                ATTEMPT,
                input_path="root://cache//root://second/path?secret",
            )
        self.event(
            job,
            1,
            30,
            "Hard Failure: unknown",
            input_path="root://first/path",
            log_body="XRootD read error: root://user:secret@second/path",
        )
        self.event(job, 2, 30, "Hard Failure: Property naming error: secret")
        self.event(job, 3, 30, "Error uploading file to object store: secret")
        self.event(
            job, 4, 30, "Hard Failure: unknown", log_body="Timeout in unrelated code"
        )
        self.event(job, 5, 30, "Science container completed with status success.")
        response = client.get(DATA)
        assert b"secret" not in response.data
        files = {f["id"]: f for f in response.json["files"]}
        assert files[1]["failure"] == "input"
        assert files[1]["host"] == "second"
        assert files[1]["replica_history"] == [
            dict(host="first", cache=None, traffic=True, outcome="retry"),
            dict(host="second", cache="cache", traffic=False, outcome=None),
        ]
        assert files[2]["failure"] == "selection"
        assert files[3]["failure"] == "storage"
        assert files[4]["failure"] == "unknown"
        assert files[5]["failure"] is None
        assert files[5]["stage"] == "done"
        assert files[5]["replica_history"][-1]["outcome"] == "writing"
