"""The diagnosis on the request's page and in the requests table, as the server sends
them. What static/diagnosis.js makes of it was checked in a browser."""

import pytest

from servicex_app.models import DatasetStatus, TransformStatus, db
from servicex_app_test.diagnosis_test_base import DiagnosisTestBase

PAGE = "/transformation-request/BR549"
TABLE = "/global-dashboard"
CARD = 'id="diagnosis"'
LOGS = {"LOGS_URL": "http://logs.example.com"}


class TestDiagnosisPage(DiagnosisTestBase):
    config = {**DiagnosisTestBase.config, **LOGS}

    def test_card(self, client, failed):
        page = client.get(PAGE).text
        assert CARD in page and "diagnosis.js" in page
        assert "canned" not in page
        assert 'data-url="/servicex/transformation/BR549/diagnosis"' in page
        assert "mc23:foo &lt;b&gt;not&lt;/b&gt; found" in page
        assert "<b>not</b>" not in page

    def test_the_card_has_a_token_that_works(self, client, failed):
        page = client.get(PAGE).text
        token = page.split('data-csrf-token="')[1].split('"')[0]
        url = "/servicex/transformation/BR549/diagnosis"
        response = client.post(url, json={}, headers={"X-CSRFToken": token})
        assert response.status_code == 202

    @pytest.mark.parametrize(
        "status, lookup_status",
        [
            (TransformStatus.bad_dataset, DatasetStatus.bad_name),
            (TransformStatus.canceled, DatasetStatus.does_not_exist),
            (TransformStatus.complete, DatasetStatus.complete),
        ],
    )
    def test_no_card_for_other_endings(self, client, status, lookup_status):
        self.add_request(status=status, lookup_status=lookup_status)
        assert CARD not in client.get(PAGE).text

    def test_a_started_diagnosis_outlives_a_new_lookup(self, client, failed):
        self.add_diagnosis()
        failed.dataset.lookup_status = DatasetStatus.complete
        db.session.commit()
        assert CARD in client.get(PAGE).text

    @pytest.mark.parametrize("state", ["on_demand", "pending", "ready", "failed"])
    def test_badge(self, client, failed, state):
        if state != "on_demand":
            self.add_diagnosis()
        if state in ("ready", "failed"):
            self.add_reply(status=state)
        page = client.get(TABLE).text
        assert 'id="diagnosis-BR549"' in page
        assert f'show_diagnosis("BR549", {{state: "{state}"}});' in page

    def test_no_badge_without_a_diagnosis(self, client):
        self.add_request(status=TransformStatus.complete)
        assert 'show_diagnosis("BR549"' not in client.get(TABLE).text


class TestStub(DiagnosisTestBase):
    config = {**DiagnosisTestBase.config, **LOGS, "AGENT_STUB": True}

    def test_the_page_says_that_the_answers_are_canned(self, client, failed):
        assert "answers are canned" in client.get(PAGE).text


class TestAgentOff(DiagnosisTestBase):
    config = {"SECRET_KEY": "secret", **LOGS}

    def test_nothing_shows(self, client, failed):
        page = client.get(PAGE)
        assert CARD not in page.text and "diagnosis.js" not in page.text
        assert "csrf" not in page.text and "Set-Cookie" not in page.headers
        table = client.get(TABLE).text
        assert 'id="diagnosis-' not in table
        assert 'show_diagnosis("' not in table


class TestAccess(DiagnosisTestBase):
    config = {
        **DiagnosisTestBase.config,
        **LOGS,
        "ENABLE_AUTH": True,
        "OAUTH_METADATA_URL": "http://localhost/none",
    }

    @pytest.mark.parametrize(
        "who, sees", [("jane", True), ("ann", True), ("otto", False)]
    )
    def test_who_sees_the_card(self, client, who, sees):
        users = {
            "jane": self.add_user("jane"),
            "ann": self.add_user("ann", admin=True),
            "otto": self.add_user("otto"),
        }
        self.add_request(submitted_by=users["jane"].id)
        self.add_diagnosis()
        self.add_reply()
        self.sign_in(client, users[who])
        page = client.get(PAGE)
        assert page.status_code == 200
        assert (CARD in page.text) is sees
        # The chat itself only comes from the API, which checks again
        assert "Try mc23." not in page.text
