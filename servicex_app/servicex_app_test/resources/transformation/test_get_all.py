# Copyright (c) 2019, IRIS-HEP
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.
#
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# * Neither the name of the copyright holder nor the names of its
#   contributors may be used to endorse or promote products derived from
#   this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
from datetime import datetime

from flask import Response
from pytest import fixture, mark
from sqlalchemy import event

from servicex_app.models import db
from servicex_app_test.resource_test_base import ResourceTestBase


class TestAllTransformationRequest(ResourceTestBase):
    @staticmethod
    def example_json():
        return [{"request_id": "123"}, {"request_id": "456"}]

    @fixture()
    def mock_return_json(self, mocker):
        import servicex_app

        mock_return_json = mocker.patch.object(
            servicex_app.models.TransformRequest,
            "return_json",
            return_value=self.example_json(),
        )
        return mock_return_json

    def test_get_all_auth_disabled(self, client, mock_return_json):
        response: Response = client.get("/servicex/transformation")
        assert response.status_code == 200
        assert response.json == self.example_json()
        mock_return_json.assert_called()

    def test_get_all_auth_enabled(
        self, mock_jwt_extended, mock_return_json, mock_requesting_user
    ):
        client = self._test_client(extra_config={"ENABLE_AUTH": True})
        with client.application.app_context():
            response = client.get(
                "/servicex/transformation", headers=self.fake_header()
            )
        assert response.status_code == 200
        assert response.json == self.example_json()
        mock_return_json.assert_called()

    def test_get_by_user(
        self, mock_jwt_extended, mock_requesting_user, mock_return_json
    ):
        user_id = mock_requesting_user.id
        client = self._test_client(extra_config={"ENABLE_AUTH": True})
        with client.application.app_context():
            response = client.get(
                f"/servicex/transformation?submitted_by={user_id}",
                headers=self.fake_header(),
            )
        assert response.status_code == 200
        assert response.json == self.example_json()
        mock_return_json.assert_called()

    @fixture
    def history(self, client):
        with client.application.app_context():
            for index, (day, user) in enumerate([(2, 1), (3, 2), (2, 1), (1, 1)]):
                row = self._generate_transform_request()
                row.request_id = f"request-{index}"
                row.submit_time = datetime(2026, 1, day)
                row.submitted_by = user
                row.failure_description = "example failure"
                db.session.add(row)
            db.session.commit()
        return client

    @mark.parametrize(
        "params, expected",
        [
            ("limit=2", [1, 2]),
            ("limit=2&offset=2", [0, 3]),
            ("limit=2&offset=4", []),
            ("limit=2&offset=1&submitted_by=1", [0, 3]),
            ("limit=1000&submitted_by=0", []),
        ],
    )
    def test_pages(self, history, params, expected):
        response = history.get(f"/servicex/transformation?{params}")
        assert response.status_code == 200
        rows = response.json["requests"]
        assert [row["request_id"] for row in rows] == [f"request-{i}" for i in expected]
        assert all("selection" in row and "failure-info" in row for row in rows)

    def test_summary_skips_large_columns(self, history):
        full = history.get("/servicex/transformation").json["requests"]
        assert len(full) == 4
        newest = next(row for row in full if row["request_id"] == "request-1")
        assert newest.pop("selection") == "(cool (is LISP))"
        assert newest.pop("failure-info") == "example failure"

        statements = []
        with history.application.app_context():

            @event.listens_for(db.engine, "before_cursor_execute")
            def capture(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)

            response = history.get("/servicex/transformation?limit=1&summary=true")
        assert response.json == {"requests": [newest]}
        assert len(statements) == 1
        sql = statements[0].lower()
        assert "limit" in sql
        assert "selection" not in sql
        assert "failure_description" not in sql

    @mark.parametrize(
        "params",
        [
            "limit=0",
            "limit=-1",
            "limit=1001",
            "limit=abc",
            "offset=1",
            "limit=2&offset=-1",
            "limit=2&offset=1.5",
            "summary=maybe",
        ],
    )
    def test_invalid_page(self, client, params):
        assert client.get(f"/servicex/transformation?{params}").status_code == 400
