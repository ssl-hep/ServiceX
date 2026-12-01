import logging

from servicex_orchestrator.backends.xcache import (
    CachePrefixSource,
    VPSConfig,
    live_servers,
)

LIVENESS = {
    "MWT2": {
        "xc2": {"address": "c112.af.uchicago.edu:1094", "live": True},
        "xc1": {"address": "c111.af.uchicago.edu:1094", "live": True},
        "xc3": {"address": "c113.af.uchicago.edu:1094", "live": False},
    },
    "OTHER": {"xc": {"address": "xcache.example.org:1094", "live": True}},
}
LIVE_MWT2 = "c111.af.uchicago.edu:1094,c112.af.uchicago.edu:1094"
VPS = VPSConfig(
    site="MWT2", liveness_url="https://vps.test/liveness", check_interval_seconds=60
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Feed:
    """A VPS liveness feed that returns, or raises, each response in turn."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_live_servers():
    assert live_servers(LIVENESS, "MWT2") == [
        "c111.af.uchicago.edu:1094",
        "c112.af.uchicago.edu:1094",
    ]
    assert live_servers(LIVENESS, "NOWHERE") is None


def test_static_prefix_without_vps():
    assert CachePrefixSource("xcache.example.org:1094").prefix() == (
        "xcache.example.org:1094"
    )
    assert CachePrefixSource("").prefix() is None
    assert CachePrefixSource(None).prefix() is None


def test_vps_prefix_takes_priority_over_the_static_one():
    feed = Feed(LIVENESS)
    source = CachePrefixSource("static:1094", VPS, fetch=feed, clock=Clock())
    assert source.prefix() == LIVE_MWT2
    assert feed.urls == ["https://vps.test/liveness"]


def test_vps_is_asked_once_per_interval():
    clock = Clock()
    changed = {"MWT2": {"xc": {"address": "c120.af.uchicago.edu:1094", "live": True}}}
    feed = Feed(LIVENESS, changed)
    source = CachePrefixSource(None, VPS, fetch=feed, clock=clock)
    assert source.prefix() == LIVE_MWT2
    clock.now += 60
    assert source.prefix() == LIVE_MWT2
    assert len(feed.urls) == 1
    clock.now += 1
    assert source.prefix() == "c120.af.uchicago.edu:1094"
    assert len(feed.urls) == 2


def test_no_live_server_means_no_prefix():
    dead = {"MWT2": {"xc": {"address": "c112.af.uchicago.edu:1094", "live": False}}}
    source = CachePrefixSource("static:1094", VPS, fetch=Feed(dead), clock=Clock())
    assert source.prefix() is None


def test_falls_back_to_the_static_prefix_until_a_good_fetch(caplog):
    clock = Clock()
    feed = Feed(OSError("connection refused"), {"OTHER": {}}, LIVENESS)
    source = CachePrefixSource("static:1094", VPS, fetch=feed, clock=clock)
    with caplog.at_level(logging.ERROR):
        assert source.prefix() == "static:1094"
        clock.now += 61
        assert source.prefix() == "static:1094"
    assert "connection refused" in caplog.text
    assert "MWT2 is not in the VPS liveness feed" in caplog.text
    clock.now += 61
    assert source.prefix() == LIVE_MWT2


def test_keeps_the_last_good_list_when_a_fetch_fails():
    clock = Clock()
    feed = Feed(LIVENESS, ValueError("not JSON"), {"MWT2": "malformed"})
    source = CachePrefixSource("static:1094", VPS, fetch=feed, clock=clock)
    assert source.prefix() == LIVE_MWT2
    clock.now += 61
    assert source.prefix() == LIVE_MWT2
    clock.now += 61
    assert source.prefix() == LIVE_MWT2
    assert len(feed.urls) == 3


def test_a_failed_fetch_waits_out_the_interval():
    clock = Clock()
    feed = Feed(OSError("down"))
    source = CachePrefixSource(None, VPS, fetch=feed, clock=clock)
    assert source.prefix() is None
    clock.now += 30
    assert source.prefix() is None
    assert len(feed.urls) == 1
