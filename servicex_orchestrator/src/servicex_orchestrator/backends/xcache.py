"""The xCache prefix a pilot gets as CACHE_PREFIX.

Either the static `transformer.cachePrefix`, or, with `transformer.cacheVPSSite`, the
site's live xCache servers from the Virtual Placement Service (VPS) liveness feed,
ported from the app's `TransformerManager.validate_caches`:

- The feed is fetched at most once per `check_interval_seconds`, the first time a
  pilot is launched after the interval has passed. A failed fetch also waits out the
  interval, so a down VPS isn't asked once per launch.
- The prefix is the site's live servers' addresses, sorted, comma-joined. No live
  server means no prefix: pilots read the storage directly.
- Until the first good fetch, and when a fetch fails or the site isn't in the feed,
  the last good list is kept, falling back to the static prefix.
"""

import json
import logging
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_LIVENESS_URL = "https://vps.cern.ch/liveness"
DEFAULT_CHECK_INTERVAL_SECONDS = 30 * 60
FETCH_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class VPSConfig:
    site: str
    liveness_url: str = DEFAULT_LIVENESS_URL
    check_interval_seconds: int = DEFAULT_CHECK_INTERVAL_SECONDS

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> Optional["VPSConfig"]:
        """None without a site: the chart renders the other settings regardless."""
        if not data or not data.get("site"):
            return None
        return cls(
            site=data["site"],
            liveness_url=data.get("liveness_url") or DEFAULT_LIVENESS_URL,
            check_interval_seconds=int(
                data.get("check_interval_seconds") or DEFAULT_CHECK_INTERVAL_SECONDS
            ),
        )


def fetch_liveness(url: str) -> Any:
    """The VPS liveness feed: {site: {server: {"address": ..., "live": ...}}}."""
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        return json.load(response)


def live_servers(liveness: Any, site: str) -> Optional[list[str]]:
    """The site's live servers' addresses, sorted. None if the site isn't listed."""
    if site not in liveness:
        return None
    return sorted(s["address"] for s in liveness[site].values() if s.get("live"))


class CachePrefixSource:
    """Gives the CACHE_PREFIX for pilots launched now. Thread-safe."""

    def __init__(
        self,
        static_prefix: Optional[str] = None,
        vps: Optional[VPSConfig] = None,
        fetch: Callable[[str], Any] = fetch_liveness,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.static_prefix = static_prefix or None
        self.vps = vps
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._last_check: Optional[float] = None
        # The prefix from the last good fetch ("" for no live server)
        self._vps_prefix: Optional[str] = None

    def prefix(self) -> Optional[str]:
        """The prefix, None for none. May block on a VPS fetch."""
        if self.vps is None:
            return self.static_prefix
        with self._lock:
            now = self._clock()
            if (
                self._last_check is None
                or now - self._last_check > self.vps.check_interval_seconds
            ):
                self._last_check = now
                self._refresh()
            if self._vps_prefix is None:
                return self.static_prefix
            return self._vps_prefix or None

    def _refresh(self) -> None:
        site = self.vps.site
        try:
            servers = live_servers(self._fetch(self.vps.liveness_url), site)
        except Exception as err:
            logger.error(
                "Couldn't read the VPS liveness feed %s: %s",
                self.vps.liveness_url,
                err,
            )
            return
        if servers is None:
            logger.error("%s is not in the VPS liveness feed", site)
            return
        logger.info("Live xCache servers for %s are %s", site, servers)
        self._vps_prefix = ",".join(servers)
