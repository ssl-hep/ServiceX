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


LLM = {
    "AGENT_LLM_MODEL": "glm-5.4",
    "AGENT_LLM_OPERATOR": "Example Lab",
    "AGENT_LLM_SEND": "minimal",
}
KEPT = "is kept for the ServiceX admins, also after the request is deleted"
OPEN = "anyone who can open this site can read the chat"


def words(page):
    """The page's text without its line breaks"""
    return " ".join(page.text.split())


class TestWhereTheTextGoes(DiagnosisTestBase):
    config = {**DiagnosisTestBase.config, **LOGS, **LLM}

    def test_minimal(self, client, failed):
        page = words(client.get(PAGE))
        assert "<strong>glm-5.4</strong>, run by <strong>Example Lab</strong>" in page
        assert "It doesn't get the request's title and selection or the log" in page
        assert "<li>the request's title and selection" not in page
        assert "<code>user.&lt;name&gt;:&hellip;</code> can have a name in it" in page
        assert "Your message goes to glm-5.4, run by Example Lab." in page
        assert KEPT not in page

    def test_full(self, client, failed):
        client.application.config["AGENT_LLM_SEND"] = "full"
        page = words(client.get(PAGE))
        assert "<li>the request's title and selection, and the log of" in page
        assert "It doesn't get" not in page

    def test_lookups(self, client, failed):
        page = words(client.get(PAGE))
        assert "To look names up" not in page and "It may look up" not in page
        client.application.config["AGENT_MCP_SERVERS"] = [
            {"name": "chicago-af", "host": "mcp.example.org"},
            {"name": "<b>two</b>", "host": "two.example.org"},
        ]
        page = words(client.get(PAGE))
        two = "&lt;b&gt;two&lt;/b&gt;"
        assert (
            "which may include words from the chat, to <strong>chicago-af</strong> at "
            f"mcp.example.org, <strong>{two}</strong> at two.example.org. These lookups use "
            "this ServiceX's account, not yours." in page
        )
        assert f"It may look up names from it at chicago-af, {two}." in page

    def test_traces(self, client, failed):
        client.application.config["AGENT_TRACES"] = True
        assert KEPT in words(client.get(PAGE))

    def test_without_a_sign_in(self, client, failed):
        page = words(client.get(PAGE))
        assert OPEN in page and "Only the submitter" not in page


class TestStub(DiagnosisTestBase):
    config = {**DiagnosisTestBase.config, **LOGS, "AGENT_STUB": True}

    def test_the_page_says_that_the_answers_are_canned(self, client, failed):
        page = client.get(PAGE).text
        assert "answers are canned" in page and "run by" not in page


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
        assert ("Only the submitter and the ServiceX admins" in page.text) is sees
        assert OPEN not in words(page)
        # The chat itself only comes from the API, which checks again
        assert "Try mc23." not in page.text
