from datetime import datetime, timedelta, timezone

import pytest

from servicex_app.models import (
    DatasetStatus,
    Diagnosis,
    DiagnosisMessage,
    DiagnosisStart,
    LogMessage,
    TransformRequest,
    TransformStatus,
    db,
)
from servicex_app_test.diagnosis_test_base import LOOKUP_ERROR, DiagnosisTestBase

URL = "/servicex/transformation/BR549/diagnosis"
MESSAGES = URL + "/messages"
STATUS = "/servicex/transformation/BR549/status"


class TestDiagnosisApi(DiagnosisTestBase):
    """With auth off: what the endpoints do. See TestAccess for who may use them."""

    def post(self, client, url, body=None):
        return client.post(url, json=body or {}, headers=self.csrf_header(client))

    def test_before_anyone_asks(self, client, failed, temporal):
        assert client.get(URL).json == {
            "request-id": "BR549",
            "issue": "does_not_exist",
            "error": LOOKUP_ERROR,
            "state": "on_demand",
            "turn": None,
            "can-retry": False,
            "can-reply": False,
            "chat-limit": None,
            "messages": [],
        }
        assert Diagnosis.query.count() == 0
        temporal.start_agent_turn.assert_not_called()

    def test_start(self, client, failed, temporal):
        response = self.post(client, URL)
        assert (response.status_code, response.json) == (202, {"turn": 0, "attempt": 1})
        temporal.start_agent_turn.assert_called_once_with("BR549", 0, 1)
        result = client.get(URL).json
        assert (result["state"], result["turn"]) == ("pending", 0)
        assert (result["can-retry"], result["can-reply"]) == (False, False)

    def test_start_by_number(self, client, failed, temporal):
        """The page's URL has the request's number, the workflow's id must not."""
        url = f"/servicex/transformation/{failed.id}/diagnosis"
        assert self.post(client, url).status_code == 202
        temporal.start_agent_turn.assert_called_once_with("BR549", 0, 1)

    def test_start_twice(self, client, failed, temporal):
        self.post(client, URL)
        assert self.post(client, URL).status_code == 409
        assert temporal.start_agent_turn.call_count == 1

    @pytest.mark.parametrize(
        "status, lookup_status",
        [
            (TransformStatus.bad_dataset, DatasetStatus.bad_name),
            (TransformStatus.fatal, DatasetStatus.internal_failure),
            (TransformStatus.canceled, DatasetStatus.does_not_exist),
            (TransformStatus.lookup, DatasetStatus.looking),
            (TransformStatus.complete, DatasetStatus.complete),
        ],
    )
    def test_nothing_to_diagnose(self, client, temporal, status, lookup_status):
        self.add_request(status=status, lookup_status=lookup_status)
        assert client.get(URL).status_code == 404
        assert self.post(client, URL).status_code == 404
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 404
        assert "diagnosis" not in client.get(STATUS).json
        temporal.start_agent_turn.assert_not_called()

    def test_unknown_request(self, client):
        assert client.get(URL).status_code == 404
        assert self.post(client, URL).status_code == 404

    def test_a_chat(self, client, failed, temporal):
        self.post(client, URL)
        tools = [{"name": "rucio_list_dids", "input": "mc23:*", "ok": True}]
        self.add_reply(tools=tools, items=[{"output": "raw"}], trace_id="tr-1")

        response = self.post(client, MESSAGES, {"message": " Are you sure? "})
        assert (response.status_code, response.json) == (202, {"turn": 1, "attempt": 1})
        temporal.start_agent_turn.assert_called_with("BR549", 1, 1)
        self.add_reply(turn=1, content="Yes.")

        result = client.get(URL).json
        assert (result["state"], result["turn"], result["can-reply"]) == (
            "ready",
            1,
            True,
        )
        first, question, answer = result["messages"]
        assert first.pop("created-at").endswith("Z")
        assert first == {
            "turn": 0,
            "role": "assistant",
            "status": "ready",
            "content": "Try mc23.",
            "tools": tools,
            "note": "ServiceX doesn't check what the assistant says about its lookups: "
            "open the list to see what came back.",
        }
        assert (question["role"], question["content"]) == ("user", "Are you sure?")
        assert (answer["turn"], answer["content"]) == (1, "Yes.")

    def test_no_message_while_a_turn_runs(self, client, failed, temporal):
        self.post(client, URL)
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 409
        self.add_reply()
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 202
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 409
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 409
        assert temporal.start_agent_turn.call_count == 2
        assert DiagnosisMessage.query.filter_by(role="user").count() == 1

    def test_no_message_before_the_diagnosis(self, client, failed):
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 409
        self.add_diagnosis()
        self.add_reply(status="failed")
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 409

    def test_retry_a_failed_turn(self, client, failed, temporal):
        self.add_diagnosis()
        self.add_reply(status="failed", content="Sorry")
        result = client.get(URL).json
        assert (result["state"], result["can-retry"]) == ("failed", True)
        assert result["messages"][0]["content"] == "Sorry"

        response = self.post(client, MESSAGES, {"retry": True})
        assert (response.status_code, response.json) == (202, {"turn": 0, "attempt": 2})
        temporal.start_agent_turn.assert_called_once_with("BR549", 0, 2)
        result = client.get(URL).json
        assert (result["state"], result["messages"]) == ("pending", [])

    def test_a_turn_without_a_reply_can_be_retried(self, client, failed):
        """And gets its own 15 minutes, not what was left of the first try's."""
        self.add_diagnosis(turn_started_at=datetime.utcnow() - timedelta(hours=1))
        assert client.get(URL).json["state"] == "failed"
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 202
        assert client.get(URL).json["state"] == "pending"

    def test_nothing_to_retry(self, client, failed):
        self.add_diagnosis()
        self.add_reply()
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 409

    def test_a_failed_follow_up_can_be_passed_over(self, client, failed):
        self.add_diagnosis(turn=1)
        self.add_reply()
        self.add_reply(turn=1, status="failed")
        result = client.get(URL).json
        assert (result["can-retry"], result["can-reply"]) == (True, True)
        assert self.post(client, MESSAGES, {"message": "Hi"}).json["turn"] == 2

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"message": ""},
            {"message": " \n"},
            {"message": "\x00"},
            {"message": "x" * 4001},
            {"message": 1},
            {"retry": "yes"},
            ["message"],
        ],
    )
    def test_bad_messages(self, client, failed, temporal, body):
        self.add_diagnosis()
        self.add_reply()
        response = client.post(MESSAGES, json=body, headers=self.csrf_header(client))
        assert response.status_code == 400
        temporal.start_agent_turn.assert_not_called()

    def test_the_longest_message(self, client, failed):
        self.add_diagnosis()
        self.add_reply()
        body = {"message": "x" * 4000}
        assert self.post(client, MESSAGES, body).status_code == 202

    @pytest.mark.parametrize("url", [URL, MESSAGES])
    def test_only_json(self, client, failed, temporal, url):
        """What a form on another site can send."""
        data = {"data": {"message": "Hi"}, "headers": self.csrf_header(client)}
        assert client.post(url, **data).status_code == 400
        temporal.start_agent_turn.assert_not_called()

    def test_temporal_is_down(self, client, failed, temporal):
        temporal.start_agent_turn.side_effect = RuntimeError("unreachable")
        before = failed.to_json()
        assert self.post(client, URL).status_code == 503
        result = client.get(URL).json
        assert (result["state"], result["can-retry"]) == ("failed", True)

        temporal.start_agent_turn.side_effect = None
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 202
        assert client.get(URL).json["state"] == "pending"
        db.session.expire_all()
        request = TransformRequest.lookup("BR549")
        assert request.to_json() == before, "the request itself never changes"

    def test_viewed_at_is_the_first_look_at_an_answer(self, client, failed):
        self.add_diagnosis()
        client.get(URL)
        assert Diagnosis.query.one().viewed_at is None
        self.add_reply()
        client.get(URL)
        first = Diagnosis.query.one().viewed_at
        assert first is not None
        client.get(URL)
        assert Diagnosis.query.one().viewed_at == first

    def test_status_and_failure_info(self, client, failed):
        assert client.get(STATUS).json["diagnosis"] == {"state": "on_demand"}
        self.add_diagnosis()
        assert client.get(STATUS).json["diagnosis"] == {"state": "pending"}
        info = client.get("/servicex/transformation/BR549").json["failure-info"]
        assert info == (
            f"{LOOKUP_ERROR}\n"
            "Find out why at http://localhost/transformation-request/BR549"
        )

    def test_the_link_is_https_behind_an_ingress(self, client, failed):
        info = client.get(
            "/servicex/transformation/BR549", base_url="http://servicex.example.org"
        ).json["failure-info"]
        assert "https://servicex.example.org/transformation-request/BR549" in info


class TestLimits(DiagnosisTestBase):
    """One at a time. test_diagnosis_postgres.py has the ones at the same time."""

    config = {
        **DiagnosisTestBase.config,
        "AGENT_MESSAGES_PER_DIAGNOSIS": 2,
        "AGENT_DIAGNOSES_PER_USER_PER_HOUR": 2,
    }

    def post(self, client, url, body=None):
        return client.post(url, json=body or {}, headers=self.csrf_header(client))

    def used(self, *minutes_ago, user_id=None):
        for minutes in minutes_ago:
            started_at = datetime.utcnow() - timedelta(minutes=minutes)
            db.session.add(DiagnosisStart(user_id=user_id, started_at=started_at))
        db.session.commit()

    def test_messages_per_diagnosis(self, client, failed, temporal):
        self.add_diagnosis(turn=1)
        self.add_reply()
        self.add_reply(turn=1)
        result = client.get(URL).json
        assert (result["can-reply"], result["chat-limit"]) == (True, None)
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 202
        self.add_reply(turn=2, status="failed")

        limit = "This chat has reached its limit of 2 messages."
        result = client.get(URL).json
        assert (result["can-reply"], result["chat-limit"]) == (False, limit)
        response = self.post(client, MESSAGES, {"message": "Hi"})
        assert (response.status_code, response.json) == (409, {"message": limit})
        assert temporal.start_agent_turn.call_count == 1
        # The last answer can still be had
        assert result["can-retry"]
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 202

    def test_diagnoses_per_hour(self, client, failed, temporal):
        self.used(50, 10)
        response = self.post(client, URL)
        assert response.status_code == 429
        assert response.json["message"] == (
            "This ServiceX allows 2 diagnoses and retries per hour for all users "
            "together. Please try again in 10 minutes."
        )
        assert 590 <= int(response.headers["Retry-After"]) <= 600
        assert Diagnosis.query.count() == 0
        temporal.start_agent_turn.assert_not_called()
        assert client.get(URL).json["state"] == "on_demand"

    def test_an_hour_later(self, client, failed):
        self.used(61, 60, 59)
        assert self.post(client, URL).status_code == 202
        assert DiagnosisStart.query.count() == 2  # and the old ones are gone

    def test_a_lower_limit_than_before(self, client, failed):
        self.used(50, 40, 30, 20)
        message = self.post(client, URL).json["message"]
        # Until only one is left
        assert "try again in 30 minutes" in message

    def test_retries_count_and_messages_do_not(self, client, failed):
        assert self.post(client, URL).status_code == 202
        self.add_reply(status="failed")
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 202
        self.add_reply_of_retry("failed")
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 429
        assert Diagnosis.query.one().attempt == 2
        self.add_reply_of_retry("ready")
        assert self.post(client, MESSAGES, {"message": "Hi"}).status_code == 202
        assert DiagnosisStart.query.count() == 2

    @staticmethod
    def add_reply_of_retry(status):
        reply = DiagnosisMessage.query.one()
        reply.attempt, reply.status = 2, status
        db.session.commit()

    def test_what_did_not_start_does_not_count(self, client, failed, temporal):
        temporal.start_agent_turn.side_effect = RuntimeError("unreachable")
        assert self.post(client, URL).status_code == 503
        assert self.post(client, MESSAGES, {"retry": True}).status_code == 503
        assert self.post(client, URL).status_code == 409
        assert DiagnosisStart.query.count() == 0

    def test_a_deleted_request_still_counts(self, client, failed):
        self.used(5)
        assert self.post(client, URL).status_code == 202
        dataset = failed.dataset
        failed.purge(db.session)
        db.session.delete(dataset)
        db.session.commit()
        self.add_request()
        assert self.post(client, URL).status_code == 429


class TestSnapshot(DiagnosisTestBase):
    config = {**DiagnosisTestBase.config, "AGENT_RSE_EXPRESSION": "type=disk"}

    def start(self, client):
        response = client.post(URL, json={}, headers=self.csrf_header(client))
        assert response.status_code == 202
        return Diagnosis.query.one()

    @staticmethod
    def add_logs(count, message="line {}", **values):
        start = datetime(2026, 12, 26, tzinfo=timezone.utc)
        for i in range(count):
            fields = {
                "id": f"log-{values}-{i}",
                "timestamp": start + timedelta(seconds=i),
                "level": "INFO",
                "level_no": 20,
                "component": "rucio_did_finder",
                "message": message.format(i),
                "dataset_id": 1234,
                **values,
            }
            db.session.add(LogMessage(**fields))
        db.session.commit()

    def test_what_the_agent_is_told(self, client, failed):
        user = self.add_user("jane")
        failed.submitted_by = user.id
        self.add_logs(2)
        self.add_logs(1, message="another dataset", dataset_id=99)
        self.add_logs(1, message="noise", level="DEBUG", level_no=10)
        diagnosis = self.start(client)
        assert diagnosis.issue == "does_not_exist"
        context = dict(diagnosis.context)
        logs = context.pop("logs")
        assert context == {
            "error": LOOKUP_ERROR,
            "did": "123-456-789",
            "title": "Test Transformation",
            "selection": "(cool (is LISP))",
            "selection_truncated": False,
            "code_generator_image": "sslhep/servicex_code_gen_func_adl_xaod:develop",
            "submit_time": "2026-12-26T12:00:00",
            "rse_expression": "type=disk",
        }
        assert [line["message"] for line in logs] == ["line 0", "line 1"]
        assert "jane" not in str(diagnosis.context)

    def test_it_stays_small(self, client, failed):
        failed.selection = "s" * 1_000_000
        self.add_logs(120, message="{}" + "é" * 5_000)
        context = self.start(client).context
        assert context["selection"] == "s" * 20_000
        assert context["selection_truncated"] is True
        assert 0 < len(context["logs"]) <= 100
        assert context["logs"][-1]["message"].startswith("119")
        assert len(str(context["logs"]).encode("unicode_escape")) < 600_000

    def test_other_finders_have_no_rse_expression(self, client, failed):
        failed.dataset.did_finder = "cernopendata"
        assert self.start(client).context["rse_expression"] is None

    def test_late_logs_are_picked_up_by_the_next_turn(self, client, failed):
        assert self.start(client).context["logs"] == []
        self.add_reply()
        self.add_logs(1)
        client.post(MESSAGES, json={"message": "Hi"}, headers=self.csrf_header(client))
        db.session.expire_all()
        context = Diagnosis.query.one().context
        assert [line["message"] for line in context["logs"]] == ["line 0"]
        assert context["error"] == LOOKUP_ERROR


class TestAgentOff(DiagnosisTestBase):
    config = {"SECRET_KEY": "secret"}

    def test_nothing_changes(self, client, failed, temporal):
        headers = self.csrf_header(client)
        assert client.get(URL).status_code == 404
        assert client.post(URL, json={}, headers=headers).status_code == 404
        body = {"message": "Hi"}
        assert client.post(MESSAGES, json=body, headers=headers).status_code == 404
        assert "diagnosis" not in client.get(STATUS).json
        request = client.get("/servicex/transformation/BR549").json
        assert request["failure-info"] == LOOKUP_ERROR
        temporal.start_agent_turn.assert_not_called()


class TestAccess(DiagnosisTestBase):
    config = {
        **DiagnosisTestBase.config,
        "ENABLE_AUTH": True,
        "OAUTH_METADATA_URL": "http://localhost/none",
    }

    @pytest.fixture(autouse=True)
    def fresh_transactions(self, client):
        """As in the real app, no request finds a transaction left by the one before.
        Here they share the test's app context, and with it the session."""
        client.application.before_request(lambda: db.session.rollback())

    @pytest.fixture
    def users(self, client):
        return {
            "submitter": self.add_user("jane"),
            "admin": self.add_user("ann", admin=True),
            "other": self.add_user("otto"),
            "pending": self.add_user("penny", pending=True),
        }

    @pytest.fixture
    def shared(self, users):
        """A request of Jane's, with an answered diagnosis."""
        self.add_request(submitted_by=users["submitter"].id)
        self.add_diagnosis()
        self.add_reply()

    def as_user(self, client, user, how):
        if how == "session":
            self.sign_in(client, user)
            return self.csrf_header(client)
        return self.bearer_header(user)

    @pytest.mark.parametrize("how", ["session", "bearer"])
    @pytest.mark.parametrize("who", ["submitter", "admin"])
    def test_allowed(self, client, users, shared, who, how):
        headers = self.as_user(client, users[who], how)
        response = client.get(URL, headers=headers)
        assert response.status_code == 200
        assert response.json["messages"][0]["content"] == "Try mc23."
        assert client.get(STATUS, headers=headers).json["diagnosis"] == {
            "state": "ready"
        }
        request = client.get("/servicex/transformation/BR549", headers=headers).json
        assert "/transformation-request/BR549" in request["failure-info"]
        body = {"message": "Hi"}
        assert client.post(MESSAGES, json=body, headers=headers).status_code == 202

    @pytest.mark.parametrize(
        "who, how, code",
        [
            ("other", "session", 403),
            ("other", "bearer", 403),
            ("pending", "session", 403),
            # auth_required already turns these away
            ("pending", "bearer", 401),
        ],
    )
    def test_refused(self, client, users, shared, temporal, who, how, code):
        headers = self.as_user(client, users[who], how)
        response = client.get(URL, headers=headers)
        assert response.status_code == code
        assert "mc23" not in response.text
        for url, body in [(URL, {}), (MESSAGES, {"message": "Hi"})]:
            assert client.post(url, json=body, headers=headers).status_code == code
        temporal.start_agent_turn.assert_not_called()
        if code == 403:
            status = client.get(STATUS, headers=headers)
            assert status.status_code == 200 and "diagnosis" not in status.json
            request = client.get("/servicex/transformation/BR549", headers=headers)
            assert request.json["failure-info"] == LOOKUP_ERROR

    def test_refused_before_it_was_started(self, client, users, temporal):
        self.add_request(submitted_by=users["submitter"].id)
        headers = self.as_user(client, users["other"], "session")
        assert client.get(URL, headers=headers).status_code == 403
        assert client.post(URL, json={}, headers=headers).status_code == 403
        assert Diagnosis.query.count() == 0

    def test_anonymous(self, client, shared):
        assert client.get(URL).status_code == 401
        headers = self.csrf_header(client)
        assert client.post(URL, json={}, headers=headers).status_code == 401
        body = {"message": "Hi"}
        assert client.post(MESSAGES, json=body, headers=headers).status_code == 401

    @pytest.mark.parametrize("change", ["deleted", "demoted"])
    def test_an_old_session_gives_no_access(self, client, users, shared, change):
        admin = users["admin"]
        headers = self.as_user(client, admin, "session")
        if change == "deleted":
            db.session.delete(admin)
        else:
            admin.admin = False
        db.session.commit()
        assert client.get(URL, headers=headers).status_code == 403

    def test_only_the_submitter_has_viewed_it(self, client, users, shared):
        client.get(URL, headers=self.bearer_header(users["admin"]))
        assert Diagnosis.query.one().viewed_at is None
        client.get(URL, headers=self.bearer_header(users["submitter"]))
        assert Diagnosis.query.one().viewed_at is not None

    @pytest.mark.parametrize("who, code", [("admin", 429), ("submitter", 202)])
    def test_the_one_who_clicks_uses_up_the_limit(self, client, users, who, code):
        client.application.config["AGENT_DIAGNOSES_PER_USER_PER_HOUR"] = 1
        self.add_request(submitted_by=users["submitter"].id)
        db.session.add(DiagnosisStart(user_id=users["admin"].id))
        db.session.commit()
        headers = self.as_user(client, users[who], "session")
        response = client.post(URL, json={}, headers=headers)
        assert response.status_code == code
        if code == 429:
            assert response.json["message"] == (
                "You can start one diagnosis or retry per hour, and you have used them "
                "up. Please try again in 60 minutes."
            )

    @pytest.mark.parametrize("url, body", [(URL, {}), (MESSAGES, {"message": "Hi"})])
    @pytest.mark.parametrize("token", [None, "", "wrong"])
    def test_a_session_needs_the_csrf_token(
        self, client, users, shared, temporal, url, body, token
    ):
        self.as_user(client, users["submitter"], "session")
        headers = {} if token is None else {"X-CSRFToken": token}
        assert client.post(url, json=body, headers=headers).status_code == 403
        # Adding a made-up API token doesn't help
        headers["Authorization"] = "Bearer nonsense"
        assert client.post(url, json=body, headers=headers).status_code == 403
        temporal.start_agent_turn.assert_not_called()
