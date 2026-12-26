"""Two users' clicks at once, which SQLite can't show: it has no row locks.

Needs a Postgres with the app's migrations. servicex_orchestrator/scripts/
schema-contract-test.sh sets one up and runs this; otherwise it is skipped.
"""

import os
import threading
from collections import Counter
from unittest.mock import MagicMock

import pytest

from servicex_app.models import Dataset, Diagnosis, TransformRequest, db
from servicex_app.temporal_adaptor import TemporalAdaptor
from servicex_app_test.diagnosis_test_base import DiagnosisTestBase

ADMIN_URL = os.environ.get("CONTRACT_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="needs CONTRACT_ADMIN_URL")

URL = "/servicex/transformation/BR549/diagnosis"
AT_ONCE = 6


class TestAtOnce(DiagnosisTestBase):
    config = {**DiagnosisTestBase.config, "SQLALCHEMY_DATABASE_URI": ADMIN_URL}

    @pytest.fixture
    def temporal(self):
        return MagicMock(TemporalAdaptor)

    @pytest.fixture
    def failed(self, client):
        yield self.add_request()
        db.session.rollback()
        TransformRequest.lookup(self.request_id).purge(db.session)
        db.session.delete(db.session.get(Dataset, 1234))
        db.session.commit()

    def post_at_once(self, client, url, body) -> Counter:
        app = client.application
        barrier = threading.Barrier(AT_ONCE)
        codes = []

        def post():
            with app.test_client() as own:
                headers = self.csrf_header(own)
                barrier.wait()
                codes.append(own.post(url, json=body, headers=headers).status_code)

        threads = [threading.Thread(target=post) for _ in range(AT_ONCE)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return Counter(codes)

    def test_one_diagnosis(self, client, failed, temporal):
        codes = self.post_at_once(client, URL, {})
        assert codes == {202: 1, 409: AT_ONCE - 1}
        temporal.start_agent_turn.assert_called_once_with("BR549", 0, 1)
        assert Diagnosis.query.filter_by(request_id="BR549").count() == 1

    @pytest.mark.parametrize(
        "body, state, started",
        [({"message": "Hi"}, "ready", (1, 1)), ({"retry": True}, "failed", (0, 2))],
    )
    def test_one_turn(self, client, failed, temporal, body, state, started):
        diagnosis = self.add_diagnosis()
        self.add_reply(status=state)
        codes = self.post_at_once(client, URL + "/messages", body)
        assert codes == {202: 1, 409: AT_ONCE - 1}
        temporal.start_agent_turn.assert_called_once_with("BR549", *started)
        db.session.expire_all()
        assert (diagnosis.turn, diagnosis.attempt) == started
