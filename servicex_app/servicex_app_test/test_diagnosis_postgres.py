"""Two users' clicks at once, which SQLite can't show: it has no row locks.

Needs a Postgres with the app's migrations. servicex_orchestrator/scripts/
schema-contract-test.sh sets one up and runs this; otherwise it is skipped.
"""

import os
import threading
from collections import Counter
from unittest.mock import MagicMock

import pytest

from servicex_app.models import (
    Dataset,
    Diagnosis,
    DiagnosisStart,
    TransformRequest,
    db,
)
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
        for request in TransformRequest.query.filter_by(did_id=1234).all():
            request.purge(db.session)
        db.session.delete(db.session.get(Dataset, 1234))
        DiagnosisStart.query.delete()
        db.session.commit()

    def post_at_once(self, client, url, body) -> Counter:
        """`url` can be a function of the client's number."""
        app = client.application
        barrier = threading.Barrier(AT_ONCE)
        codes = []

        def post(number):
            address = url(number) if callable(url) else url
            with app.test_client() as own:
                headers = self.csrf_header(own)
                barrier.wait()
                codes.append(own.post(address, json=body, headers=headers).status_code)

        threads = [threading.Thread(target=post, args=[i]) for i in range(AT_ONCE)]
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
        assert DiagnosisStart.query.count() == 1  # the other clicks cost nothing

    @pytest.fixture
    def more(self, client, failed):
        """As many failed requests as there are clicks"""
        ids = [f"BR549-{i}" for i in range(AT_ONCE)]
        for request_id in ids:
            request = self._generate_transform_request()
            request.id, request.request_id = None, request_id
            request.status = failed.status
            request.failure_description = failed.failure_description
            db.session.add(request)
        db.session.commit()
        return ids

    @pytest.mark.parametrize("what", ["start", "retry"])
    def test_the_hourly_limit(self, client, more, temporal, what):
        client.application.config["AGENT_DIAGNOSES_PER_USER_PER_HOUR"] = 3
        db.session.add(DiagnosisStart())
        for request_id in more if what == "retry" else []:
            # Never started, so failed
            db.session.add(
                Diagnosis(request_id=request_id, issue="does_not_exist", context={})
            )
        db.session.commit()
        path = "/messages" if what == "retry" else ""
        codes = self.post_at_once(
            client,
            lambda i: URL.replace("BR549", more[i]) + path,
            {"retry": True} if what == "retry" else {},
        )
        assert codes == {202: 2, 429: AT_ONCE - 2}
        assert temporal.start_agent_turn.call_count == 2
        assert DiagnosisStart.query.count() == 3

    def test_the_last_message(self, client, failed, temporal):
        client.application.config["AGENT_MESSAGES_PER_DIAGNOSIS"] = 2
        self.add_diagnosis(turn=1)
        self.add_reply(turn=1)
        codes = self.post_at_once(client, URL + "/messages", {"message": "Hi"})
        assert codes == {202: 1, 409: AT_ONCE - 1}
        self.add_reply(turn=2)
        codes = self.post_at_once(client, URL + "/messages", {"message": "Hi"})
        assert codes == {409: AT_ONCE}
        assert temporal.start_agent_turn.call_count == 1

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
