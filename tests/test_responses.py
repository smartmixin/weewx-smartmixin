"""One case per row of the response table (plan §4.5): action, cursor and log level."""

import logging
import ssl
import urllib.error

import pytest

from helpers import KEY_PREFIX, NGINX_413, T0, error_body, make_series
from user import smartmixin as sm

LOGGER = "user.smartmixin"


def logs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == level]


@pytest.fixture
def live(thread_factory, archive, fake_server, fake_clock, caplog):
    """A thread in LIVE mode whose cursor is T0 (one record already accepted)."""
    series = make_series(T0, 40)
    db = archive(series[:1])
    fake_server.newest = None
    fake_clock.t = T0 + 30
    thread = thread_factory(db=db)
    thread.handle([])
    assert thread.mode == sm.LIVE
    thread.handle([series[0]])
    assert thread.cursor == T0
    thread.series = series
    thread.db = db
    fake_server.requests.clear()
    caplog.clear()
    return thread


def send(thread, fake_clock, n=1):
    """Archive and queue the next n records, then wake the thread once."""
    start = thread.cursor + 300
    recs = [r for r in thread.series if start <= r["dateTime"] < start + n * 300]
    thread.db.add(recs)
    fake_clock.t = max(fake_clock.t, recs[-1]["dateTime"] + 5)
    thread.handle(recs)
    return recs


def paused_for(thread, fake_clock):
    return thread.not_before - fake_clock.now()


# -- classify() ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, code, retry_after, kind, wait",
    [
        (200, None, None, "OK", 0),
        (204, None, None, "OK", 0),
        (400, "invalid_payload", None, "SKIP", 0),
        (400, "future_timestamp", None, "SKIP", 0),
        (400, None, None, "BACKOFF", 0),
        (400, "bad_request", None, "BACKOFF", 0),
        (401, "unknown_key", None, "BLOCK", 3600),
        (403, "insecure_transport", None, "BLOCK", 3600),
        (403, "protocol_mismatch", None, "BLOCK", 3600),
        (403, None, None, "BLOCK", 3600),
        (403, "push_stations_disabled", "3600", "PAUSE", 3600),
        (503, "push_stations_disabled", "1800", "PAUSE", 1800),
        (503, "push_stations_disabled", None, "PAUSE", 3600),
        (404, None, None, "BLOCK", 3600),
        (405, None, None, "BLOCK", 3600),
        (410, None, None, "BLOCK", 3600),
        (301, None, None, "BLOCK", 3600),
        (302, None, None, "BLOCK", 3600),
        (413, "too_many_records", None, "SPLIT", 0),
        (413, None, None, "SPLIT", 0),
        (429, "throttled", "60", "PAUSE", 60),
        (429, "too_many_failures", "600", "PAUSE", 600),
        (429, None, None, "PAUSE", 60),
        (503, None, None, "BACKOFF", 0),
        (503, None, "120", "BACKOFF", 120),
        (500, None, None, "BACKOFF", 0),
        (502, None, None, "BACKOFF", 0),
        (504, None, None, "BACKOFF", 0),
        (408, None, None, "BACKOFF", 0),
    ],
)
def test_classify(status, code, retry_after, kind, wait):
    assert sm.classify(status, code, retry_after) == sm.Action(getattr(sm, kind), wait)


# -- 2xx -------------------------------------------------------------------------------------


def test_success_advances_and_logs_info(live, fake_clock, caplog):
    recs = send(live, fake_clock)
    assert live.cursor == recs[-1]["dateTime"]
    assert live.mode == sm.LIVE
    assert any("1 record" in m for m in logs(caplog, logging.INFO))


def test_success_not_logged_without_log_success(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    db = archive()
    fake_server.newest = None
    thread = thread_factory(db=db, log_success=False)
    thread.handle([])
    caplog.clear()
    rec = make_series(T0, 1)[0]
    db.add(rec)
    thread.handle([rec])
    assert thread.cursor == T0
    assert logs(caplog, logging.INFO) == []


def test_success_with_bad_json_is_a_success_with_warning(live, fake_server, fake_clock, caplog):
    fake_server.reply("POST", 200, b"<html>proxy page</html>")
    recs = send(live, fake_clock)
    assert live.cursor == recs[-1]["dateTime"]
    assert logs(caplog, logging.WARNING)


def test_refused_and_issues_logged_once_an_hour(live, fake_server, fake_clock, caplog):
    counts = {
        "stored": 0,
        "duplicates": 0,
        "throttled": 0,
        "refused_future": 0,
        "refused_invalid": 1,
        "newest": T0,
        "issues": [{"field": "outTemp", "reason": "out_of_range", "count": 1}],
    }
    fake_server.reply("POST", 200, counts, times=3)
    send(live, fake_clock)
    first = [m for m in logs(caplog, logging.INFO) if "outTemp" in m]
    assert len(first) == 1 and "out_of_range" in first[0]
    send(live, fake_clock)
    assert len([m for m in logs(caplog, logging.INFO) if "outTemp" in m]) == 1
    fake_clock.advance(3601)
    send(live, fake_clock)
    assert len([m for m in logs(caplog, logging.INFO) if "outTemp" in m]) == 2


# -- 400 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        error_body("invalid_payload", "no valid record"),
        {"detail": {"code": "invalid_payload", "message": "x"}, "stored": 0, "refused_invalid": 2},
        error_body("future_timestamp", "in the future"),
    ],
)
def test_400_skips_the_chunk(live, fake_server, fake_clock, caplog, body):
    fake_server.reply("POST", 400, body)
    recs = send(live, fake_clock, n=2)
    assert live.cursor == recs[-1]["dateTime"]
    assert live.mode == sm.LIVE
    assert len(fake_server.posts) == 1
    assert logs(caplog, logging.ERROR)
    # nothing retried later either
    more = send(live, fake_clock)
    assert fake_server.posts[-1] == [sm.clean_record(more[0], frozenset(), None)]


@pytest.mark.parametrize(
    "body",
    [
        b"<html>400 Bad Request</html>",
        b"",
        {"error": "bad request"},
        error_body("bad_request", "from a proxy"),
    ],
)
def test_400_without_a_smartmixin_code_backs_off(live, fake_server, fake_clock, caplog, body):
    """A 400 from a proxy or CDN (no code, or one SmartMixin does not send) must not drop the
    batch: back off and send it again."""
    before = live.cursor
    fake_server.reply("POST", 400, body)
    recs = send(live, fake_clock, n=2)
    assert live.cursor == before
    assert live.mode == sm.SYNC
    assert 54 <= paused_for(live, fake_clock) <= 66
    fake_clock.t = live.not_before
    live.handle([])
    assert fake_server.posts[-1] == [sm.clean_record(r, frozenset(), None) for r in recs]
    assert live.cursor == recs[-1]["dateTime"]


def test_400_future_timestamp_mentions_clock(live, fake_server, fake_clock, caplog):
    fake_server.reply("POST", 400, error_body("future_timestamp", "in the future"))
    send(live, fake_clock)
    errors = logs(caplog, logging.ERROR)
    assert errors and any("clock" in m and "NTP" in m for m in errors)


# -- blocked: 401 / 403 / 404 / 405 / 410 / 3xx ----------------------------------------------


@pytest.mark.parametrize(
    "status, code, words",
    [
        (401, "unknown_key", ["rejected the key", "prefix " + KEY_PREFIX, "restart WeeWX"]),
        (403, "insecure_transport", ["insecure_transport"]),
        (403, "protocol_mismatch", ["another protocol", "new SmartMixin station"]),
        (403, None, ["403"]),
        (404, None, ["server_url"]),
        (405, None, ["server_url"]),
        (410, None, ["server_url"]),
        (302, None, ["redirect refused"]),
        (301, None, ["redirect refused"]),
    ],
)
def test_blocked(live, fake_server, fake_clock, caplog, status, code, words):
    before = live.cursor
    fake_server.reply("POST", status, error_body(code) if code else b"")
    send(live, fake_clock)
    assert live.cursor == before
    assert live.mode == sm.SYNC
    assert paused_for(live, fake_clock) == pytest.approx(3600)
    errors = logs(caplog, logging.ERROR)
    assert errors
    for word in words:
        assert any(word in m for m in errors), (word, errors)


def test_blocked_error_logged_even_without_log_failure(
    thread_factory, archive, fake_server, caplog
):
    thread = thread_factory(db=archive(), log_failure=False)
    fake_server.reply("GET", 401, error_body("unknown_key"))
    thread.handle([])
    assert logs(caplog, logging.ERROR)


# -- kill switch -----------------------------------------------------------------------------


@pytest.mark.parametrize("status", [503, 403])
def test_push_stations_disabled_pauses(live, fake_server, fake_clock, caplog, status):
    before = live.cursor
    fake_server.reply(
        "POST", status, error_body("push_stations_disabled"), headers={"Retry-After": "3600"}
    )
    send(live, fake_clock)
    assert live.cursor == before
    assert live.mode == sm.SYNC
    assert paused_for(live, fake_clock) == pytest.approx(3600)
    assert any("paused by SmartMixin" in m for m in logs(caplog, logging.WARNING))
    assert logs(caplog, logging.ERROR) == []


# -- 413 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [error_body("too_many_records"), NGINX_413])
def test_413_splits_in_half(live, fake_server, fake_clock, caplog, body):
    fake_server.reply("POST", 413, body)
    recs = send(live, fake_clock, n=4)
    assert [len(p) for p in fake_server.posts] == [4, 2, 2]
    assert live.cursor == recs[-1]["dateTime"]
    assert sorted(fake_server.stored) == [T0] + [r["dateTime"] for r in recs]
    assert len(logs(caplog, logging.WARNING)) == 1
    assert live.mode == sm.LIVE


def test_413_down_to_single_records(live, fake_server, fake_clock, caplog):
    fake_server.reply("POST", 413, NGINX_413, times=7)
    recs = send(live, fake_clock, n=4)
    assert [len(p) for p in fake_server.posts] == [4, 2, 1, 1, 2, 1, 1]
    assert live.cursor == recs[-1]["dateTime"]
    assert len([m for m in logs(caplog, logging.ERROR) if "too large" in m]) == 4
    assert len(logs(caplog, logging.WARNING)) == 1


def test_413_split_cursor_advances_per_sub_chunk(live, fake_server, fake_clock):
    fake_server.reply("POST", 413, NGINX_413)
    fake_server.reply("POST", 200, {"stored": 2})
    fake_server.reply("POST", 503, b"")
    recs = send(live, fake_clock, n=4)
    assert live.cursor == recs[1]["dateTime"]
    assert live.mode == sm.SYNC


# -- 429 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code, header, wait",
    [
        ("throttled", "60", 60),
        ("too_many_failures", "600", 600),
        (None, None, 60),
    ],
)
def test_429_waits_retry_after(live, fake_server, fake_clock, caplog, code, header, wait):
    before = live.cursor
    fake_server.reply(
        "POST",
        429,
        error_body(code) if code else b"",
        headers={"Retry-After": header} if header else None,
    )
    send(live, fake_clock)
    assert live.cursor == before
    assert live.mode == sm.SYNC
    assert paused_for(live, fake_clock) == pytest.approx(wait)
    warnings = logs(caplog, logging.WARNING)
    assert warnings
    if code:
        assert any(code in m for m in warnings)


# -- 5xx / 408 / transport: backoff ----------------------------------------------------------


@pytest.mark.parametrize(
    "status, body",
    [
        (503, b""),
        (500, b"<html>500</html>"),
        (502, b"bad gateway"),
        (504, b""),
        (408, b""),
    ],
)
def test_server_errors_back_off(live, fake_server, fake_clock, caplog, status, body):
    before = live.cursor
    fake_server.reply("POST", status, body)
    send(live, fake_clock)
    assert live.cursor == before
    assert live.mode == sm.SYNC
    assert 54 <= paused_for(live, fake_clock) <= 66
    assert logs(caplog, logging.WARNING)


def test_503_retry_after_longer_than_backoff(live, fake_server, fake_clock):
    fake_server.reply("POST", 503, b"", headers={"Retry-After": "900"})
    send(live, fake_clock)
    assert paused_for(live, fake_clock) == pytest.approx(900)


def test_backoff_doubles_to_cap_then_resets(live, fake_server, fake_clock, caplog):
    fake_server.reply("POST", 503, b"")
    send(live, fake_clock)
    waits = [paused_for(live, fake_clock)]
    for _ in range(7):
        fake_server.reply("GET", 503, b"")
        fake_clock.t = live.not_before
        live.handle([])
        waits.append(paused_for(live, fake_clock))
    expected = [60, 120, 240, 480, 960, 1800, 1800, 1800]
    for got, want in zip(waits, expected):
        assert want * 0.9 <= got <= want * 1.1, (waits, expected)
    # a success resets the backoff
    fake_clock.t = live.not_before
    live.handle([])
    assert live.mode == sm.LIVE
    fake_server.reply("POST", 503, b"")
    send(live, fake_clock)
    assert 54 <= paused_for(live, fake_clock) <= 66


def test_backoff_log_levels(live, fake_server, fake_clock, caplog):
    fake_server.reply("POST", 503, b"")
    send(live, fake_clock)
    assert len(logs(caplog, logging.WARNING)) == 1
    caplog.clear()
    fake_server.reply("GET", 503, b"")
    fake_clock.t = live.not_before
    live.handle([])
    assert logs(caplog, logging.WARNING) == []
    assert logs(caplog, logging.INFO)
    # after 24 h of failing: ERROR
    caplog.clear()
    fake_clock.advance(86400)
    fake_server.reply("GET", 503, b"")
    live.handle([])
    assert logs(caplog, logging.ERROR)


def test_transient_failures_quiet_without_log_failure(thread_factory, archive, fake_server, caplog):
    thread = thread_factory(db=archive(), log_failure=False)
    fake_server.reply("GET", 503, b"")
    thread.handle([])
    assert logs(caplog, logging.WARNING) == []
    assert logs(caplog, logging.INFO) == []


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("Temporary failure in name resolution"),
        ConnectionResetError(104, "Connection reset by peer"),
        TimeoutError("timed out"),
    ],
)
def test_transport_error_backs_off(live, fake_server, fake_clock, caplog, exc):
    before = live.cursor
    fake_server.fail("POST", exc)
    send(live, fake_clock)
    assert live.cursor == before
    assert live.mode == sm.SYNC
    assert 54 <= paused_for(live, fake_clock) <= 66
    assert logs(caplog, logging.WARNING)


def test_certificate_problem_backs_off_at_least_900(live, fake_server, fake_clock, caplog):
    fake_server.fail(
        "POST", urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    )
    send(live, fake_clock)
    assert paused_for(live, fake_clock) >= 900
    errors = logs(caplog, logging.ERROR)
    assert errors and any("certificate" in m and "clock" in m for m in errors)
