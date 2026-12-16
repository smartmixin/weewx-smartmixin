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
    """BE-4 adds `response_codes`; every one of them must have a handling rule."""
    codes = contract.get("response_codes")
    if codes is None:
        pytest.skip("contract has no response_codes yet (BE-4)")
    codes = list(codes)
    assert set(codes) <= set(sm.KNOWN_CODES)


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
    } <= set(sm.KNOWN_CODES)
