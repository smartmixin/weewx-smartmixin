"""The vendored backend contract (`protocols.weewx` of backend ingest_contract.json) must match
the extension. When the backend contract changes, update tests/fixtures/ingest_contract_weewx.json
in the same change."""

import urllib.parse

import pytest

from helpers import KEY, load_fixture
from user import smartmixin as sm


@pytest.fixture
def contract():
    return load_fixture("ingest_contract_weewx.json")


def test_default_url(contract):
    assert sm.DEFAULT_SERVER_URL == contract["url"]
    assert urllib.parse.urlsplit(contract["url"]).path == contract["path"]


def test_state_url_derived(contract):
    assert sm.parse_server_url(contract["url"]) == (contract["url"], contract["state_url"])


def test_max_records(contract):
    assert sm.MAX_RECORDS == contract["max_records_per_request"]


def test_method_and_transport(contract):
    assert contract["method"] == "POST"
    assert contract["insecure_http"] is False
    assert contract["transports"] == [{"port": 443, "scheme": "https"}]
    host = urllib.parse.urlsplit(contract["url"]).hostname
    with pytest.raises(sm.ConfigError):
        sm.parse_server_url("http://%s%s" % (host, contract["path"]))


def test_auth_header(contract, make_client, fake_server):
    make_client().post(b'{"records":[]}')
    req = fake_server.requests[0]
    header = contract["auth"]["header"]
    assert req.unredirected[header.capitalize()] == contract["auth"]["value"].format(key=KEY)


def test_response_codes_known(contract):
    """Every code the server publishes has a handling rule."""
    assert set(contract["response_codes"]) <= set(sm.KNOWN_CODES)


# What the extension does with each published (code, status), as the README tells the user.
EXPECTED_ACTIONS = {
    "client_unsupported": sm.BLOCK,
    "unknown_key": sm.BLOCK,
    "too_many_failures": sm.PAUSE,
    "push_stations_disabled": sm.PAUSE,
    "throttled": sm.PAUSE,
    "insecure_transport": sm.BLOCK,
    "protocol_mismatch": sm.BLOCK,
    "method_not_allowed": sm.BLOCK,
    "invalid_payload": sm.SKIP,
    "future_timestamp": sm.SKIP,
    "too_many_records": sm.SPLIT,
}


def test_response_statuses(contract):
    codes = contract["response_codes"]
    assert set(codes) == set(EXPECTED_ACTIONS)
    for code, status in codes.items():
        assert sm.classify(status, code).kind == EXPECTED_ACTIONS[code], code


def test_body_limits(contract):
    assert sm.MAX_BODY_BYTES < contract["max_body_bytes"]
    assert contract["content_length_required"] is True
    assert contract["state_method"] == "GET"


def test_known_codes_cover_be4():
    assert {
        "unknown_key",
        "too_many_failures",
        "push_stations_disabled",
        "throttled",
        "insecure_transport",
        "invalid_payload",
        "future_timestamp",
        "too_many_records",
        "protocol_mismatch",
        "method_not_allowed",
        "client_unsupported",
    } <= set(sm.KNOWN_CODES)


class _ReadSpy(dict):
    """A /state body that records every key the extension reads."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read = set()

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __contains__(self, key):
        self.read.add(key)
        return super().__contains__(key)


def test_state_fields(contract, thread_factory, fake_server, fake_clock, monkeypatch):
    """The extension reads only the /state fields the server publishes, and the fake server
    answers with exactly those."""
    published = set(contract["state_fields"])
    hooks = {"client", "min_post_interval_s", "backfill_max_days"}
    assert {"newest", "oldest"} | hooks <= published
    body = _ReadSpy(
        newest=None,
        oldest=None,
        protocol="weewx",
        server_time=fake_clock.t,
        max_records_per_request=contract["max_records_per_request"],
        client={"latest": "0.3.0", "status": "outdated", "message": "update"},
        min_post_interval_s=5,
        backfill_max_days=30,
    )
    assert set(body) == published
    thread = thread_factory(backfill_days=365)
    monkeypatch.setattr(
        thread.client, "get_state", lambda: sm.ServerReply(200, None, None, body, None)
    )
    thread._read_state()
    assert body.read, "the spy saw no read: the test would pass vacuously"
    assert body.read <= published
    # The 0.3.0 hooks are read, so the server can rely on them.
    assert hooks <= body.read
    assert set(fake_server.state_body()) == published
