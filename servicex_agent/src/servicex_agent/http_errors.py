import time
from datetime import timedelta
from email.utils import parsedate_to_datetime

import httpx2


def retry_after(headers: httpx2.Headers) -> timedelta | None:
    """How long the other side wants us to wait"""
    try:
        if (ms := headers.get("retry-after-ms")) is not None:
            return timedelta(milliseconds=max(float(ms), 0))
        if (value := headers.get("retry-after")) is None:
            return None
        if value.strip().replace(".", "", 1).isdecimal():
            return timedelta(seconds=float(value))
        seconds = parsedate_to_datetime(value).timestamp() - time.time()
        return timedelta(seconds=max(seconds, 0))
    except (OverflowError, TypeError, ValueError):
        return None
