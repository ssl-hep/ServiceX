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
from collections import defaultdict
from unittest.mock import MagicMock

from flask import Flask

from servicex_app import metrics
from servicex_app.models import DatasetStatus, TransformStatus, UserModel, db
from servicex_app_test.resource_test_base import ResourceTestBase


class TestMetrics(ResourceTestBase):
    def test_scrape_reports_domain_gauges(self):
        client = self._test_client()
        with client.application.app_context():
            running = self._generate_transform_request()
            running.request_id = "running-1"
            running.status = TransformStatus.running
            running.files_completed = 3
            running.files_failed = 1

            complete = self._generate_transform_request()
            complete.request_id = "complete-1"
            complete.status = TransformStatus.complete
            complete.files_completed = 2
            complete.files_failed = 0

            dataset = self._generate_dataset()
            dataset.lookup_status = DatasetStatus.complete

            db.session.add_all(
                [
                    running,
                    complete,
                    dataset,
                    UserModel(email="a@example.com", name="A", sub="a", pending=True),
                    UserModel(email="b@example.com", name="B", sub="b", pending=False),
                    UserModel(email="c@example.com", name="C", sub="c"),
                ]
            )
            db.session.commit()
            db.session.query(UserModel).filter_by(email="c@example.com").update(
                {"pending": None}
            )
            db.session.commit()

        response = client.get("/metrics")

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert 'servicex_transform_requests{status="running"} 1.0' in body
        assert 'servicex_transform_requests{status="complete"} 1.0' in body
        assert 'servicex_transform_requests{status="fatal"} 0.0' in body
        assert 'servicex_transform_files{outcome="completed"} 5.0' in body
        assert 'servicex_transform_files{outcome="failed"} 1.0' in body
        assert 'servicex_datasets{lookup_status="complete"} 1.0' in body
        assert 'servicex_datasets{lookup_status="looking"} 0.0' in body
        assert 'servicex_users{state="pending"} 1.0' in body
        assert 'servicex_users{state="approved"} 2.0' in body
        assert "servicex_app_info{" in body

    def test_refresh_failure_is_logged_and_rolled_back(self, mocker):
        mock_db = mocker.patch("servicex_app.models.db")
        mock_db.session.query.side_effect = RuntimeError("database is down")
        app = MagicMock()

        metrics._refresh_domain_metrics(app)

        app.logger.exception.assert_called_once()
        mock_db.session.rollback.assert_called_once()

    def test_disabled_by_config(self):
        app = Flask(__name__)
        app.config["ENABLE_METRICS"] = False

        assert metrics.init_metrics(app) is None
        assert not app.before_request_funcs

    def test_multiprocess_mode_uses_gunicorn_exporter(
        self, mocker, monkeypatch, tmp_path
    ):
        multiproc_dir = tmp_path / "prometheus_multiproc"
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(multiproc_dir))
        # Keep the real gauges, and the global prometheus registry, untouched
        monkeypatch.setattr(metrics, "_gauges", defaultdict(MagicMock))
        exporter = mocker.patch(
            "prometheus_flask_exporter.multiprocess.GunicornInternalPrometheusMetrics"
        )
        app = Flask(__name__)

        result = metrics.init_metrics(app)

        assert result is exporter.return_value
        exporter.assert_called_once()
        assert exporter.call_args.args == (app,)
        assert exporter.call_args.kwargs["path"] == metrics.METRICS_PATH
        assert multiproc_dir.is_dir()
