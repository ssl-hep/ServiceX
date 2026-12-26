from datetime import datetime

from pytest import fixture

from servicex_app.models import (
    DatasetStatus,
    Diagnosis,
    DiagnosisMessage,
    TransformStatus,
    db,
)
from servicex_app_test.resource_test_base import ResourceTestBase

LOOKUP_ERROR = "mc23:foo <b>not</b> found"


class DiagnosisTestBase(ResourceTestBase):
    """A request that failed because its dataset doesn't exist, in a real (SQLite)
    database."""

    request_id = "BR549"

    @fixture
    def client(self):
        client = self._test_client(extra_config={"AGENT_ENABLED": True})
        with client.application.app_context():
            yield client

    @fixture
    def failed(self, client):
        return self.add_request()

    def add_request(
        self,
        status=TransformStatus.bad_dataset,
        lookup_status=DatasetStatus.does_not_exist,
        **values,
    ):
        dataset = self._generate_dataset()
        dataset.lookup_status = lookup_status
        request = self._generate_transform_request()
        request.submit_time = datetime(2026, 12, 26, 12)
        request.finish_time = datetime(2026, 12, 26, 12, 1)
        request.status = status
        request.failure_description = LOOKUP_ERROR
        for name, value in values.items():
            setattr(request, name, value)
        db.session.add_all([dataset, request])
        db.session.commit()
        return request

    def add_diagnosis(self, **values):
        diagnosis = Diagnosis(
            request_id=self.request_id,
            issue="does_not_exist",
            **{
                "context": {},
                "turn": 0,
                "attempt": 1,
                "turn_started_at": datetime.utcnow(),
                **values,
            },
        )
        db.session.add(diagnosis)
        db.session.commit()
        return diagnosis

    def add_reply(self, turn=0, attempt=1, status="ready", content="Try mc23.", **more):
        """What the orchestrator saves for the agent."""
        diagnosis = Diagnosis.query.filter_by(request_id=self.request_id).one()
        db.session.add(
            DiagnosisMessage(
                diagnosis_id=diagnosis.id,
                turn=turn,
                attempt=attempt,
                role=DiagnosisMessage.ASSISTANT,
                status=status,
                content=content,
                **more,
            )
        )
        db.session.commit()
