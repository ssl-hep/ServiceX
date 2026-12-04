from pytest import fixture, mark

from servicex_app.models import LogMessage
from servicex_app_test.resource_test_base import ResourceTestBase
from servicex_app_test.resources.log_seeding import ALL_LEVELS, seed_logs


class TestDatasetLogs(ResourceTestBase):
    """
    The parameters are parsed by the same LogQuery as the transformation logs
    endpoint, whose tests cover every edge case. These check that the dataset
    endpoint reads the DID finder's records and wires each parameter through.
    """

    module = "servicex_app.resources.datasets.logs"

    @fixture
    def dataset(self, mocker):
        dataset = self._generate_dataset()
        mock_dataset_cls = mocker.patch(f"{self.module}.Dataset")
        mock_dataset_cls.find_by_id.return_value = dataset
        return dataset

    @staticmethod
    def _url(dataset_id, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return f"/servicex/datasets/{dataset_id}/logs" + (f"?{query}" if query else "")

    def test_not_found(self, client, mocker):
        mock_dataset_cls = mocker.patch(f"{self.module}.Dataset")
        mock_dataset_cls.find_by_id.return_value = None
        response = client.get(self._url(999))
        assert response.status_code == 404
        assert "999" in response.json["message"]
        mock_dataset_cls.find_by_id.assert_called_once_with(999)

    def test_non_integer_id_is_not_routed(self, client):
        assert client.get("/servicex/datasets/abc/logs").status_code == 404

    def test_oldest_first_with_fields(self, client, dataset):
        seed_logs(client, ["INFO", "ERROR", "INFO"], dataset_id=dataset.id)
        response = client.get(self._url(dataset.id))
        assert response.status_code == 200
        body = response.json
        assert body["dataset_id"] == dataset.id
        assert [log["message"] for log in body["logs"]] == [
            "message 0",
            "message 1",
            "message 2",
        ]
        assert set(body["logs"][0]) == {
            "timestamp",
            "level",
            "level_no",
            "logger",
            "component",
            "message",
            "extra",
        }
        assert body["logs"][1]["level"] == "ERROR"
        assert body["logs"][1]["extra"] == {"n": 1}

    def test_only_this_datasets_records(self, client, dataset):
        seed_logs(client, ["ERROR"], dataset_id=dataset.id)
        seed_logs(client, ["ERROR", "ERROR"], dataset_id=dataset.id + 1)
        seed_logs(client, ["ERROR", "ERROR"], request_id="some-transform")
        response = client.get(self._url(dataset.id))
        assert response.json["total"] == 1

    def test_level_is_a_minimum(self, client, dataset):
        seed_logs(client, ALL_LEVELS, dataset_id=dataset.id)
        response = client.get(self._url(dataset.id, level="error"))
        assert [log["level"] for log in response.json["logs"]] == [
            "ERROR",
            "CRITICAL",
        ]

    def test_component_filter(self, client, dataset):
        seed_logs(
            client,
            ["INFO", "INFO"],
            components=["did-finder-rucio", "app"],
            dataset_id=dataset.id,
        )
        response = client.get(self._url(dataset.id, component="did-finder-rucio"))
        assert [log["message"] for log in response.json["logs"]] == ["message 0"]

    def test_since_is_strictly_after(self, client, dataset):
        seed_logs(client, ["INFO"] * 3, dataset_id=dataset.id)
        response = client.get(self._url(dataset.id, since="2026-01-01T12:00:01Z"))
        assert [log["message"] for log in response.json["logs"]] == ["message 2"]

    @mark.parametrize(
        "params, bad_value",
        [({"level": "BOGUS"}, "BOGUS"), ({"since": "yesterday"}, "yesterday")],
    )
    def test_bad_parameters(self, client, dataset, params, bad_value):
        response = client.get(self._url(dataset.id, **params))
        assert response.status_code == 400
        assert bad_value in response.json["message"]

    def test_pagination(self, client, dataset):
        seed_logs(client, ["INFO"] * 12, dataset_id=dataset.id)
        response = client.get(self._url(dataset.id, page=2, per_page=5))
        body = response.json
        assert body["page"] == 2
        assert body["per_page"] == 5
        assert body["pages"] == 3
        assert body["total"] == 12
        assert body["has_next"] is True
        assert [log["message"] for log in body["logs"]] == [
            f"message {i}" for i in range(5, 10)
        ]

    def test_default_page_size(self, client, dataset):
        response = client.get(self._url(dataset.id))
        assert response.json["per_page"] == LogMessage.PAGE_SIZE

    def test_requires_auth(self, dataset):
        client = self._test_client(extra_config={"ENABLE_AUTH": True})
        response = client.get(self._url(dataset.id))
        assert response.status_code == 401
