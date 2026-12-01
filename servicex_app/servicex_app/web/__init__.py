from flask import current_app
from .kibana_url_filter import filter_kibana_url


def create_kibana_link(transform_id=None, log_level="INFO"):
    """Kibana link for a request's logs, or None when LOGS_URL is not configured
    (e.g. logging.logstash.enabled=false in the chart)."""
    log_url = current_app.config.get("LOGS_URL")
    if not log_url:
        return None
    return filter_kibana_url(log_url, transform_id, log_level)
