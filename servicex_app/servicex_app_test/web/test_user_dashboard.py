import re

from flask import Response, url_for
from pytest import fixture, mark

from servicex_app.models import TransformStatus

from .web_test_base import WebTestBase


class TestUserDashboard(WebTestBase):

    @fixture
    def mock_query(self, mocker):
        mock_tr = mocker.patch("servicex_app.web.dashboard.TransformRequest")
        return mock_tr.query.filter_by.return_value.order_by.return_value

    @fixture
    def mock_query_two_filters(self, mocker):
        mock_tr = mocker.patch("servicex_app.web.dashboard.TransformRequest")
        return mock_tr.query.filter_by().filter_by.return_value.order_by.return_value

    def test_get_empty_state(
        self, client, user, mock_query_two_filters, captured_templates
    ):
        with client.session_transaction() as sess:
            sess["user_id"] = user.id
        print(sess)
        pagination = mock_query_two_filters.paginate(
            page=1, per_page=15, total=0, items=[]
        )
        mock_query_two_filters.paginate.return_value = pagination
        response: Response = client.get(
            url_for("user-dashboard"), headers=self.fake_header()
        )
        assert response.status_code == 200
        template, context = captured_templates[0]
        assert template.name == "user_dashboard.html"
        assert context["pagination"] == pagination

    def test_get_with_results(
        self, client, user, mock_query_two_filters, captured_templates
    ):
        with client.session_transaction() as sess:
            sess["user_id"] = user.id
        print(sess)
        items = [self._test_transformation_req(id=i + 1) for i in range(3)]
        pagination = mock_query_two_filters.paginate(
            page=1, per_page=15, total=100, items=items
        )
        mock_query_two_filters.paginate.return_value = pagination
        response: Response = client.get(
            url_for("user-dashboard"), headers=self.fake_header()
        )
        assert response.status_code == 200
        template, context = captured_templates[0]
        assert template.name == "user_dashboard.html"
        assert context["pagination"] == pagination

    @mark.parametrize("status", [s for s in TransformStatus])
    def test_only_unfinished_requests_can_be_canceled(
        self, client, user, mock_query_two_filters, status
    ):
        with client.session_transaction() as sess:
            sess["user_id"] = user.id
        req = self._test_transformation_req(
            status=status, files=0, files_completed=0, files_failed=0
        )
        page = mock_query_two_filters.paginate.return_value
        page.items = [req]
        page.pages = 1
        response: Response = client.get(
            url_for("user-dashboard"), headers=self.fake_header()
        )
        assert response.status_code == 200
        html = response.data.decode()
        assert (f'id="cancel-{req.request_id}"' in html) == (not status.is_complete)

        # The page's script stops polling a request, and removes its Cancel button, at
        # every finished status and at no other.
        finished = re.search(r"if \((status === [^)]*)\) \{\s*watched\.delete", html)
        assert (f'"{status.string_name}"' in finished.group(1)) == status.is_complete
