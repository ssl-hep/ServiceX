from datetime import datetime, timedelta

import pytest

from servicex_app.models import (
    DatasetStatus,
    Diagnosis,
    DiagnosisMessage,
    TransformRequest,
    TransformStatus,
    db,
)
from servicex_app_test.diagnosis_test_base import DiagnosisTestBase

OLD = timedelta(minutes=17)


class TestDiagnosisState(DiagnosisTestBase):
    def test_on_demand_until_someone_asks(self, failed):
        assert failed.is_diagnosable
        assert failed.diagnosis_state == "on_demand"
        assert failed.diagnosis_badge == "on_demand"

    @pytest.mark.parametrize(
        "status, lookup_status",
        [
            (TransformStatus.bad_dataset, DatasetStatus.bad_name),
            # Another request looks the dataset up again, or has found it since
            (TransformStatus.bad_dataset, DatasetStatus.looking),
            (TransformStatus.bad_dataset, DatasetStatus.complete),
            (TransformStatus.fatal, DatasetStatus.internal_failure),
            (TransformStatus.fatal, DatasetStatus.does_not_exist),
            (TransformStatus.canceled, DatasetStatus.does_not_exist),
            (TransformStatus.lookup, DatasetStatus.does_not_exist),
            (TransformStatus.complete, DatasetStatus.complete),
        ],
    )
    def test_nothing_to_diagnose(self, client, status, lookup_status):
        request = self.add_request(status=status, lookup_status=lookup_status)
        assert not request.is_diagnosable
        assert request.diagnosis_state is None
        assert request.diagnosis_badge is None

    def test_pending_then_ready(self, failed):
        self.add_diagnosis()
        assert failed.diagnosis_state == "pending"
        self.add_reply()
        db.session.expire_all()
        assert failed.diagnosis_state == "ready"

    def test_a_canceled_request_hides_its_diagnosis(self, failed):
        self.add_diagnosis()
        failed.status = TransformStatus.canceled
        assert failed.diagnosis_state is None

    def test_a_diagnosis_outlives_a_later_lookup(self, failed):
        self.add_diagnosis()
        self.add_reply()
        failed.dataset.lookup_status = DatasetStatus.complete
        assert failed.diagnosis_state == "ready"

    @pytest.mark.parametrize("started", [None, OLD])
    def test_no_reply_is_a_failure_in_the_end(self, failed, started):
        self.add_diagnosis(turn_started_at=started and datetime.utcnow() - started)
        assert failed.diagnosis_state == "failed"

    def test_a_reply_counts_however_late(self, failed):
        self.add_diagnosis(turn_started_at=datetime.utcnow() - OLD)
        self.add_reply()
        assert failed.diagnosis_state == "ready"

    def test_a_retry_forgets_the_last_attempt(self, failed):
        self.add_diagnosis(attempt=2)
        self.add_reply(attempt=1, status="failed")
        assert failed.diagnosis_state == "pending"

    def test_the_badge_ignores_the_chat(self, failed):
        diagnosis = self.add_diagnosis(turn=1)
        self.add_reply()
        assert (failed.diagnosis_state, failed.diagnosis_badge) == ("pending", "ready")
        self.add_reply(turn=1, status="failed")
        db.session.expire(diagnosis)
        assert (failed.diagnosis_state, failed.diagnosis_badge) == ("failed", "ready")

    def test_messages_are_in_order(self, failed):
        diagnosis = self.add_diagnosis(turn=1)
        self.add_reply(turn=1)
        db.session.add(
            DiagnosisMessage(diagnosis_id=diagnosis.id, turn=1, role="user", content="")
        )
        self.add_reply(turn=0)
        db.session.expire(diagnosis)
        assert [(m.turn, m.role) for m in diagnosis.messages] == [
            (0, "assistant"),
            (1, "user"),
            (1, "assistant"),
        ]

    def test_purge_deletes_the_diagnosis_and_the_chat(self, failed):
        self.add_diagnosis()
        self.add_reply()
        failed.purge(db.session)
        db.session.commit()
        for model in (TransformRequest, Diagnosis, DiagnosisMessage):
            assert model.query.count() == 0
