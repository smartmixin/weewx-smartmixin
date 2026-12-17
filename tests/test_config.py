"""[StdRESTful][[SmartMixin]] parsing and validation (plan §3, §6)."""

import logging

import pytest
import weewx.restx

from helpers import KEY, KEY_PREFIX, FakeEngine, make_config
from user import smartmixin as sm


def settings_for(section, **kwargs):
    config = make_config(section, **kwargs)
    site = weewx.restx.get_site_dict(config, "SmartMixin")
    return sm.parse_settings(site, config)


# -- defaults ------------------------------------------------------------------------------


def test_defaults_applied():
    s = settings_for({"key": KEY})
    assert s.key == KEY
    assert s.post_url == sm.DEFAULT_SERVER_URL == "https://ingest.smartmixin.io/api/push/v1/weewx"
    assert s.state_url == sm.DEFAULT_SERVER_URL + "/state"
    assert s.timeout == 15
    assert s.log_success is True
    assert s.log_failure is True
    assert s.exclude == frozenset()
    assert s.data_binding == "wx_binding"
    assert s.skip_upload is False
    assert s.backfill is True
    assert s.backfill_days == 365


def test_settings_repr_and_str_hide_the_key():
    s = settings_for({"key": KEY})
    for text in (repr(s), str(s)):
        assert KEY not in text
        assert KEY_PREFIX in text
        assert "backfill=True" in text and "backfill_days=365" in text


# -- service not started -------------------------------------------------------------------


def _service(config):
    engine = FakeEngine()
    svc = sm.SmartMixin(engine, config)
    return engine, svc


def test_enable_false_starts_nothing():
    engine, svc = _service(make_config({"key": KEY, "enable": "false"}))
    assert engine.bindings == []
    assert getattr(svc, "archive_thread", None) is None
    svc.shutDown()


def test_missing_section_starts_nothing():
    engine, svc = _service(make_config(None))
    assert engine.bindings == []
    assert getattr(svc, "archive_thread", None) is None


@pytest.mark.parametrize("raw", ["replace_me", "", "   "])
def test_no_key_logs_info_and_starts_nothing(raw, caplog):
    engine, svc = _service(make_config({"key": '"%s"' % raw}))
    assert engine.bindings == []
    assert getattr(svc, "archive_thread", None) is None
    infos = [r for r in caplog.records if r.levelno == logging.INFO and "no key" in r.getMessage()]
    assert infos, caplog.text


def test_missing_key_option_logs_info(caplog):
    engine, svc = _service(make_config({"exclude_fields": "ET"}))
    assert engine.bindings == []
    assert any(r.levelno == logging.INFO and "no key" in r.getMessage() for r in caplog.records)


# -- key validation ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, length",
    [
        (KEY[:-1], 23),
        (KEY[:-1] + "u", 24),
        (KEY[:10] + " " + KEY[11:], 24),
        (KEY + "a", 25),
        (KEY[:-1] + "!", 24),
    ],
)
def test_malformed_key_refused(raw, length):
    with pytest.raises(sm.ConfigError) as exc:
        settings_for({"key": '"%s"' % raw})
    msg = str(exc.value)
    assert "24-character upload key shown in the SmartMixin app" in msg
    assert "got %d characters" % length in msg
    assert raw.strip() not in msg


def test_malformed_key_logs_error_and_starts_nothing(caplog):
    engine, svc = _service(make_config({"key": KEY[:-1]}))
    assert engine.bindings == []
    assert getattr(svc, "archive_thread", None) is None
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and "24-character" in errors[0].getMessage()
    assert KEY[:-1] not in caplog.text


def test_key_given_as_list_refused():
    # configobj turns "a, b" into a list
    with pytest.raises(sm.ConfigError):
        settings_for({"key": "abcd, efgh"})


@pytest.mark.parametrize(
    "raw",
    [
        KEY.upper(),
        "  " + KEY + "  ",
        KEY.replace("0", "O"),
        KEY.upper().replace("0", "o"),
    ],
)
def test_key_canonicalized(raw):
    assert sm.canonical_key(raw) == KEY
    assert settings_for({"key": '"%s"' % raw}).key == KEY


def test_canonical_key_maps_i_and_l_to_one():
    raw = "IL" + KEY[2:]
    assert sm.canonical_key(raw) == "11" + KEY[2:]
    assert sm.canonical_key("il" + KEY[2:]) == "11" + KEY[2:]


@pytest.mark.parametrize("raw", [None, "", KEY[:-1], KEY + "x", KEY[:-1] + "u", 12345])
def test_canonical_key_rejects(raw):
    assert sm.canonical_key(raw) is None


def test_key_prefix():
    assert sm.key_prefix(KEY) == KEY_PREFIX
    assert sm.KEY_PREFIX_LENGTH == 4
    assert sm.KEY_LENGTH == 24
    assert sm.KEY_ALPHABET == "0123456789abcdefghjkmnpqrstvwxyz"


# -- server_url ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://ingest.smartmixin.io/api/push/v1/weewx",
        "https://user:pw@ingest.smartmixin.io/api/push/v1/weewx",
        "https://user@ingest.smartmixin.io/api/push/v1/weewx",
        "https://ingest.smartmixin.io/api/push/v1/weewx?x=1",
        "https://ingest.smartmixin.io/api/push/v1/weewx#frag",
        "ftp://ingest.smartmixin.io/api/push/v1/weewx",
        "ingest.smartmixin.io/api/push/v1/weewx",
        "https:///api/push/v1/weewx",
        "",
    ],
)
def test_server_url_refused(url):
    with pytest.raises(sm.ConfigError):
        sm.parse_server_url(url)


@pytest.mark.parametrize(
    "url, post",
    [
        ("http://127.0.0.1:8000/api/push/v1/weewx", "http://127.0.0.1:8000/api/push/v1/weewx"),
        ("http://localhost:8000/api/push/v1/weewx/", "http://localhost:8000/api/push/v1/weewx"),
        ("http://[::1]:8000/api/push/v1/weewx", "http://[::1]:8000/api/push/v1/weewx"),
        (
            "https://ingest.smartmixin.io/api/push/v1/weewx/",
            "https://ingest.smartmixin.io/api/push/v1/weewx",
        ),
        (
            "https://ingest.smartmixin.io/api/push/v1/weewx//",
            "https://ingest.smartmixin.io/api/push/v1/weewx",
        ),
    ],
)
def test_server_url_accepted(url, post):
    assert sm.parse_server_url(url) == (post, post + "/state")


def test_invalid_server_url_starts_nothing(caplog):
    engine, svc = _service(make_config({"key": KEY, "server_url": "http://example.com/x"}))
    assert engine.bindings == []
    assert any(
        r.levelno == logging.ERROR and "server_url" in r.getMessage() for r in caplog.records
    )


def test_server_url_option_used():
    s = settings_for({"key": KEY, "server_url": "http://127.0.0.1:8000/api/push/v1/weewx/"})
    assert s.post_url == "http://127.0.0.1:8000/api/push/v1/weewx"
    assert s.state_url == "http://127.0.0.1:8000/api/push/v1/weewx/state"


# -- timeout, logging, binding, skip_upload ------------------------------------------------


@pytest.mark.parametrize("value, expected", [("5", 5), ("120", 120), ("30", 30)])
def test_timeout_bounds_ok(value, expected):
    assert settings_for({"key": KEY, "timeout": value}).timeout == expected


@pytest.mark.parametrize("value", ["4", "121", "0", "-1", "abc", "1.5"])
def test_timeout_bounds_refused(value):
    with pytest.raises(sm.ConfigError):
        settings_for({"key": KEY, "timeout": value})


def test_log_success_inherited_from_root():
    s = settings_for({"key": KEY}, root_options="log_success = False\nlog_failure = False")
    assert s.log_success is False
    assert s.log_failure is False


def test_log_success_section_overrides_root():
    s = settings_for({"key": KEY, "log_success": "True"}, root_options="log_success = False")
    assert s.log_success is True


def test_data_binding_from_stdarchive():
    config = make_config({"key": KEY})
    config["StdArchive"]["data_binding"] = "other_binding"
    site = weewx.restx.get_site_dict(config, "SmartMixin")
    assert sm.parse_settings(site, config).data_binding == "other_binding"


def test_data_binding_defaults_to_wx_binding_without_stdarchive_option():
    config = make_config({"key": KEY})
    del config["StdArchive"]["data_binding"]
    site = weewx.restx.get_site_dict(config, "SmartMixin")
    assert sm.parse_settings(site, config).data_binding == "wx_binding"


def test_data_binding_section_option_wins():
    assert (
        settings_for({"key": KEY, "data_binding": "other_binding"}).data_binding == "other_binding"
    )


def test_unknown_data_binding_refused():
    with pytest.raises(sm.ConfigError) as exc:
        settings_for({"key": KEY, "data_binding": "nope_binding"})
    assert "nope_binding" in str(exc.value)


def test_skip_upload_parsed():
    assert settings_for({"key": KEY, "skip_upload": "true"}).skip_upload is True


# -- exclude_fields ------------------------------------------------------------------------


def test_exclude_fields_string():
    s = settings_for({"key": KEY, "exclude_fields": "lightning_distance"})
    assert s.exclude == frozenset({"lightning_distance"})


def test_exclude_fields_list():
    s = settings_for({"key": KEY, "exclude_fields": "lightning_distance, ET"})
    assert s.exclude == frozenset({"lightning_distance", "ET"})


def test_exclude_fields_case_sensitive_and_stripped():
    assert sm.parse_exclude_fields([" et ", "UV", ""]) == frozenset({"et", "UV"})


@pytest.mark.parametrize("name", ["dateTime", "usUnits", "interval"])
def test_exclude_fields_envelope_refused(name, caplog):
    assert sm.parse_exclude_fields(["ET", name]) == frozenset({"ET"})
    assert any(r.levelno == logging.ERROR and name in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("name", ["light-ning", "2fast", "out Temp", "*", "rain;drop"])
def test_exclude_fields_invalid_names_ignored(name, caplog):
    assert sm.parse_exclude_fields([name, "ET"]) == frozenset({"ET"})
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_exclude_fields_none_and_empty():
    assert sm.parse_exclude_fields(None) == frozenset()
    assert sm.parse_exclude_fields("") == frozenset()
    assert sm.parse_exclude_fields([]) == frozenset()


# -- backfill, backfill_days ---------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected", [("true", True), ("false", False), ("yes", True), ("no", False)]
)
def test_backfill_parsed(value, expected):
    assert settings_for({"key": KEY, "backfill": value}).backfill is expected


def test_backfill_garbage_refused():
    with pytest.raises(sm.ConfigError) as exc:
        settings_for({"key": KEY, "backfill": "maybe"})
    assert "backfill" in str(exc.value)


@pytest.mark.parametrize("value, expected", [("1", 1), ("365", 365), ("3650", 3650), (" 30 ", 30)])
def test_backfill_days_accepted(value, expected):
    assert settings_for({"key": KEY, "backfill_days": '"%s"' % value}).backfill_days == expected


@pytest.mark.parametrize("value", ["0", "-1", "3651", "abc", "1.5", "30, 60", ""])
def test_backfill_days_refused(value):
    with pytest.raises(sm.ConfigError) as exc:
        settings_for({"key": KEY, "backfill_days": value if "," in value else '"%s"' % value})
    assert "backfill_days" in str(exc.value) and "3650" in str(exc.value)


def test_backfill_days_refused_starts_nothing(caplog):
    engine, svc = _service(make_config({"key": KEY, "backfill_days": "0"}))
    assert engine.bindings == []
    assert any(
        r.levelno == logging.ERROR and "backfill_days" in r.getMessage() for r in caplog.records
    )
