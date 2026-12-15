from flask import Response, url_for
from pytest import fixture

from .web_test_base import WebTestBase


class TestDatasets(WebTestBase):

    @fixture
    def mock_query(self, mocker):
        mock_ds = mocker.patch("servicex_app.web.datasets.Dataset")
        query = mock_ds.query
        filtered = query.filter_by.return_value
        return {
            "raw": query.filter().order_by.return_value,
            "filtered": filtered.filter().order_by.return_value,
        }

    def test_default_filters_out_stale(
        self, client, user, mock_query, captured_templates
    ):
        pagination = mock_query["filtered"].paginate(
            page=1, per_page=15, total=0, items=[]
        )
        mock_query["filtered"].paginate.return_value = pagination
        response: Response = client.get(url_for("datasets"), headers=self.fake_header())
        assert response.status_code == 200
        template, context = captured_templates[0]
        assert template.name == "datasets.html"
        assert context["pagination"] == pagination
        assert context["active_sort"] == "last_used"
        assert context["active_order"] == "desc"
        assert context["show_deleted"] is False

    def test_show_deleted_true_skips_stale_filter(
        self, client, user, mock_query, captured_templates
    ):
        pagination = mock_query["raw"].paginate(page=1, per_page=15, total=0, items=[])
        mock_query["raw"].paginate.return_value = pagination
        response: Response = client.get(
            url_for("datasets") + "?show_deleted=true",
            headers=self.fake_header(),
        )
        assert response.status_code == 200
        template, context = captured_templates[0]
        assert template.name == "datasets.html"
        assert context["show_deleted"] is True

    def test_sort_and_order_are_applied(
        self, client, user, mock_query, captured_templates
    ):
        pagination = mock_query["filtered"].paginate(
            page=1, per_page=15, total=0, items=[]
        )
        mock_query["filtered"].paginate.return_value = pagination
        response: Response = client.get(
            url_for("datasets") + "?sort=events&order=asc",
            headers=self.fake_header(),
        )
        assert response.status_code == 200
        template, context = captured_templates[0]
        assert context["active_sort"] == "events"
        assert context["active_order"] == "asc"

    def test_invalid_sort_choice_returns_400(self, client, user, mock_query):
        response: Response = client.get(
            url_for("datasets") + "?sort=bogus",
            headers=self.fake_header(),
        )
        assert response.status_code == 400

    def test_filtered_datasets(self, client):
        from datetime import datetime, timedelta
        from servicex_app.models import Dataset, DatasetStatus, db

        with client.application.app_context():
            today = datetime.utcnow().replace(hour=12)
            for i in range(20):
                db.session.add(
                    Dataset(
                        id=100 + i,
                        name=f"MC23.Sample_{i}%",
                        did_finder="rucio" if i < 18 else "xrootd",
                        lookup_status=(
                            DatasetStatus.complete if i < 18 else DatasetStatus.looking
                        ),
                        last_used=today - timedelta(days=int(i == 18)),
                        stale=i == 19,
                    )
                )
            db.session.commit()

            def page(**args):
                response = client.get("/datasets", query_string=args)
                assert response.status_code == 200
                return response.text

            assert 'id="request-count">18<' in page()
            assert 'id="dataset-row-118"' not in page()
            assert 'id="dataset-row-118"' in page(date="yesterday", q="118")
            assert 'id="dataset-row-119"' not in page(date="all")
            assert 'id="dataset-row-119"' in page(
                show_deleted="true", status="looking", finder="xrootd"
            )
            assert 'id="request-count">1<' in page(q="sample_4%")
            assert "No matching datasets" in page(q="sample_4%", finder="xrootd")
            html = page(
                date="all",
                status="complete",
                q="mc23",
                finder="rucio",
                sort="name",
                order="asc",
                page=2,
            )
            assert 'data-column="events"' not in html
            assert 'data-column="used"' not in html
            assert 'data-column="updated"' in html
            assert html.count('id="dataset-row-') == 3
            assert "status=complete" in html and "finder=rucio" in html
            assert 'id="request-count">1<' in page(
                date="custom",
                **{
                    "from": str((today - timedelta(days=1)).date()),
                    "to": str((today - timedelta(days=1)).date()),
                },
            )
            assert client.get("/datasets?status=invalid").status_code == 400
