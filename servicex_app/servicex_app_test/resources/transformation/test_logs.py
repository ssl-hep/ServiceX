from datetime import datetime, timedelta, timezone

from pytest import fixture, mark

from servicex_app.models import LogMessage, db
from servicex_app_test.resource_test_base import ResourceTestBase

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
ALL_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class TestTransformationLogs(ResourceTestBase):
    module = "servicex_app.resources.transformation.logs"

    @fixture
    def transform(self, mocker):
        transform = self._generate_transform_request()
        mock_tr_cls = mocker.patch(f"{self.module}.TransformRequest")
        mock_tr_cls.lookup.return_value = transform
        return transform

    @staticmethod
    def _url(request_id, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return f"/servicex/transformation/{request_id}/logs" + (
            f"?{query}" if query else ""
        )

    @staticmethod
    def _seed_logs(client, request_id, levels, components=None):
        """
        Insert one LogMessage row per entry in `levels` for `request_id`.

        Record i is shaped so tests can assert on it without reading it back:
          - id is "<request_id>-<i:03d>". The zero padding keeps string order
            the same as insertion order, matching for_request's id tiebreaker.
          - timestamp is BASE_TIME + i seconds, so insertion order is time
            order, and a `since` of BASE_TIME + n seconds keeps records n+1
            onward.
          - level_no is derived from the level name, the same way the Vector
            aggregator does it, so the `level` filter runs against real values.
            An unknown name gets 0.
          - message is "message <i>", so tests can check which records came
            back and in what order.
          - extra is {"n": i}, to check that the JSON column round-trips.
          - logger is always "servicex.transformer".

        `components`, when given, sets each record's component, one entry per
        level. Without it every record's component is "transformer".

        Timestamps are timezone-aware UTC, to match the timestamptz column.
        SQLite stores them without an offset, which is why the resource
        converts `since` to UTC before comparing.

        The rows are committed in their own app context, so they are visible
        to the requests the test client makes afterwards.
        """
        with client.application.app_context():
            for i, level in enumerate(levels):
                db.session.add(
                    LogMessage(
                        id=f"{request_id}-{i:03d}",
                        timestamp=BASE_TIME + timedelta(seconds=i),
                        level=level,
                        level_no=LogMessage.LEVELS.get(level, 0),
                        logger="servicex.transformer",
                        component=components[i] if components else "transformer",
                        message=f"message {i}",
                        extra={"n": i},
                        request_id=request_id,
                    )
                )
            db.session.commit()

    def test_not_found(self, client, mocker):
        mock_tr_cls = mocker.patch(f"{self.module}.TransformRequest")
        mock_tr_cls.lookup.return_value = None
        response = client.get(self._url("no-such-request"))
        assert response.status_code == 404
        assert "no-such-request" in response.json["message"]

    def test_oldest_first_with_fields(self, client, transform):
        self._seed_logs(client, transform.request_id, ["INFO", "ERROR", "INFO"])
        response = client.get(self._url(transform.request_id))
        assert response.status_code == 200
        body = response.json
        assert body["request_id"] == transform.request_id
        assert [log["message"] for log in body["logs"]] == [
            "message 0",
            "message 1",
            "message 2",
        ]
        first = body["logs"][0]
        assert set(first) == {
            "timestamp",
            "level",
            "level_no",
            "logger",
            "component",
            "message",
            "extra",
        }
        assert first["level"] == "INFO"
        assert first["level_no"] == 20
        assert first["logger"] == "servicex.transformer"
        assert first["component"] == "transformer"
        assert first["extra"] == {"n": 0}
        assert (
            datetime.fromisoformat(first["timestamp"]).replace(tzinfo=timezone.utc)
            == BASE_TIME
        )

    def test_only_this_request(self, client, transform):
        self._seed_logs(client, transform.request_id, ["INFO"])
        self._seed_logs(client, "some-other-request", ["ERROR", "ERROR"])
        response = client.get(self._url(transform.request_id))
        assert response.json["total"] == 1

    @mark.parametrize(
        "level, expected",
        [
            ("WARNING", ["WARNING", "ERROR", "CRITICAL"]),
            ("debug", ALL_LEVELS),
            ("Critical", ["CRITICAL"]),
        ],
    )
    def test_level_is_a_minimum(self, client, transform, level, expected):
        self._seed_logs(client, transform.request_id, ALL_LEVELS)
        response = client.get(self._url(transform.request_id, level=level))
        assert response.status_code == 200
        assert [log["level"] for log in response.json["logs"]] == expected

    def test_unknown_level(self, client, transform):
        response = client.get(self._url(transform.request_id, level="BOGUS"))
        assert response.status_code == 400
        assert "BOGUS" in response.json["message"]

    def test_component_filter(self, client, transform):
        self._seed_logs(
            client,
            transform.request_id,
            ["INFO", "INFO", "INFO"],
            components=["transformer", "app", "transformer"],
        )
        response = client.get(self._url(transform.request_id, component="app"))
        assert response.status_code == 200
        assert [log["message"] for log in response.json["logs"]] == ["message 1"]

    @mark.parametrize(
        "since",
        [
            "2026-01-01T12:00:01Z",
            "2026-01-01T12:00:01%2B00:00",  # +00:00, URL encoded
            "2026-01-01T13:00:01%2B01:00",  # same instant in another zone
            "2026-01-01T12:00:01",  # naive is read as UTC
        ],
    )
    def test_since_is_strictly_after(self, client, transform, since):
        self._seed_logs(client, transform.request_id, ["INFO"] * 4)
        response = client.get(self._url(transform.request_id, since=since))
        assert response.status_code == 200
        assert [log["message"] for log in response.json["logs"]] == [
            "message 2",
            "message 3",
        ]

    def test_bad_since(self, client, transform):
        response = client.get(self._url(transform.request_id, since="yesterday"))
        assert response.status_code == 400
        assert "yesterday" in response.json["message"]

    def test_filters_combine(self, client, transform):
        self._seed_logs(
            client,
            transform.request_id,
            ["ERROR", "ERROR", "INFO", "ERROR"],
            components=["app", "transformer", "transformer", "transformer"],
        )
        response = client.get(
            self._url(
                transform.request_id,
                level="ERROR",
                component="transformer",
                since="2026-01-01T12:00:01Z",
            )
        )
        assert [log["message"] for log in response.json["logs"]] == ["message 3"]

    def test_pagination(self, client, transform):
        self._seed_logs(client, transform.request_id, ["INFO"] * 60)
        response = client.get(self._url(transform.request_id, page=2))
        body = response.json
        assert body["page"] == 2
        assert body["per_page"] == LogMessage.PAGE_SIZE
        assert body["total"] == 60
        assert body["pages"] == 2
        assert body["has_next"] is False
        assert len(body["logs"]) == 10
        assert body["logs"][0]["message"] == "message 50"

        first = client.get(self._url(transform.request_id)).json
        assert first["has_next"] is True

    @mark.parametrize("per_page, expected", [("5", 5), ("0", 1), ("10000", 500)])
    def test_per_page_is_clamped(self, client, transform, per_page, expected):
        response = client.get(self._url(transform.request_id, per_page=per_page))
        assert response.status_code == 200
        assert response.json["per_page"] == expected

    def test_page_past_the_end_is_empty(self, client, transform):
        self._seed_logs(client, transform.request_id, ["INFO"])
        response = client.get(self._url(transform.request_id, page=5))
        assert response.status_code == 200
        assert response.json["logs"] == []

    def test_requires_auth(self, transform):
        client = self._test_client(extra_config={"ENABLE_AUTH": True})
        response = client.get(self._url(transform.request_id))
        assert response.status_code == 401
