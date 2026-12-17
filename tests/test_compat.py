"""Forward-compatibility hooks (0.3.0, compat-plan section A).

Extensions in the field are rarely updated, so the server needs a few levers that every
version already understands: an upgrade notice and pacing in /state, a clear message for
`client_unsupported`, a safety valve when a server-side mistake refuses records with an
unknown 400 code, and a POST 2xx body the client never chokes on. Every field is optional:
when the server sends none of them, 0.2.0 behaviour is unchanged.
"""

import json
import logging

import pytest

from helpers import T0, error_body, make_series
from user import smartmixin as sm

LOGGER = "user.smartmixin"
DAY = 86400
HOUR = 3600


def logs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == level]


def stamps(records):
    return [r["dateTime"] for r in records]


def resync(thread, fake_clock):
    """One more sync, as after a pause or at the hourly probe."""
    fake_clock.t = max(fake_clock.t, thread.not_before)
    thread.mode = sm.SYNC
    thread.handle([])


# -- 1. upgrade notice -----------------------------------------------------------------------


def _outdated(message="Version 0.4.0 fixes the rain rate. Please update.", latest="0.4.0"):
    return {"latest": latest, "status": "outdated", "message": message}


def test_outdated_logs_one_warning_a_day(thread_factory, archive, fake_server, fake_clock, caplog):
    fake_server.client = _outdated()
    thread = thread_factory(db=archive())
    thread.handle([])
    notices = [m for m in logs(caplog, logging.WARNING) if "fixes the rain rate" in m]
    assert len(notices) == 1
    assert sm.VERSION in notices[0]
    assert "update" in notices[0].lower()
    fake_clock.advance(23 * HOUR)
    resync(thread, fake_clock)
    assert len([m for m in logs(caplog, logging.WARNING) if "fixes the rain rate" in m]) == 1
    fake_clock.advance(HOUR + 1)
    resync(thread, fake_clock)
    assert len([m for m in logs(caplog, logging.WARNING) if "fixes the rain rate" in m]) == 2
    assert thread.mode == sm.LIVE


def test_state_read_once_a_day_by_a_client_that_never_fails(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """A healthy client is never paused, so it would never read /state again: it does once a
    day, so the notice and the pacing reach it (one GET a day, nothing else changes)."""
    series = make_series(T0, 2 * 288 + 10)
    db = archive(series[:1])
    fake_server.newest = None
    fake_clock.t = T0 + 30
    thread = thread_factory(db=db)
    thread.handle([])
    fake_server.client = _outdated()
    for rec in series:
        db.add(rec)
        fake_clock.t = max(fake_clock.t, rec["dateTime"] + 5)
        thread.handle([rec])
    assert sorted(fake_server.stored) == stamps(series)
    assert all(n == 1 for n in fake_server.post_counts.values())
    assert len(fake_server.gets) == 3  # startup, then after 24 h and 48 h
    notices = [m for m in logs(caplog, logging.WARNING) if "fixes the rain rate" in m]
    assert len(notices) == 2
    assert thread.mode == sm.LIVE


def test_outdated_message_is_sanitized(thread_factory, archive, fake_server, caplog):
    fake_server.client = _outdated(message="\x1b[31mplease\nupdate\r now" + "x" * 1000)
    thread_factory(db=archive()).handle([])
    notices = [m for m in logs(caplog, logging.WARNING) if "please update now" in m]
    assert len(notices) == 1
    assert "\x1b" not in notices[0] and "\n" not in notices[0] and "\r" not in notices[0]
    assert "x" * (sm.MESSAGE_MAX_LENGTH + 1) not in notices[0]


@pytest.mark.parametrize("message", [None, 42, "", "   ", ["a"]])
def test_outdated_without_a_message_uses_fallback(
    thread_factory, archive, fake_server, caplog, message
):
    fake_server.client = _outdated(message=message, latest="0.4.0")
    thread_factory(db=archive()).handle([])
    warnings = logs(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "0.4.0" in warnings[0] and "newer version" in warnings[0]


@pytest.mark.parametrize(
    "client",
    [
        None,
        "outdated",
        ["outdated"],
        42,
        {},
        {"status": "ok", "latest": "0.4.0", "message": "fine"},
        {"status": "unknown", "message": "who are you"},
        {"status": "OUTDATED", "message": "case matters"},
        {"status": ["outdated"], "message": "not a string"},
        {"status": None},
        {"latest": "0.4.0", "message": "no status"},
    ],
)
def test_client_block_anything_else_is_ignored(
    thread_factory, archive, fake_server, fake_clock, caplog, client
):
    fake_server.client = client
    thread = thread_factory(db=archive())
    thread.handle([])
    assert thread.mode == sm.LIVE
    assert logs(caplog, logging.WARNING) == []
    assert logs(caplog, logging.ERROR) == []


def test_outdated_latest_is_sanitized(thread_factory, archive, fake_server, caplog):
    fake_server.client = _outdated(message=None, latest="9.9\n<script>" + "9" * 200)
    thread_factory(db=archive()).handle([])
    warnings = logs(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "\n" not in warnings[0] and "9" * 100 not in warnings[0]


# -- 2. server-tunable pacing ----------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (2, 2),
        (30, 30),
        (30.0, 30),
        (600, 600),
        (601, 600),
        (10**12, 600),
        (1e300, 600),
        (1, 2),
        (0, 2),
        (-5, 2),
        (-(10**12), 2),
        (None, 2),
        ("30", 2),
        (True, 2),
        (2.5, 2),
        ([30], 2),
        ({"s": 30}, 2),
    ],
)
def test_min_post_interval_is_clamped(thread_factory, fake_server, value, expected):
    fake_server.min_post_interval_s = value
    thread = thread_factory()
    thread._read_state()
    assert thread.post_interval == expected


def _gap(thread_factory, archive, fake_server, fake_clock, days=3, **kwargs):
    """The server has a record from `days` ago; the archive holds everything since."""
    now = T0 + 400 * DAY
    series = make_series(now - days * DAY, days * 288)
    db = archive(series)
    fake_server.seed([sm.clean_record(series[0])])
    fake_clock.t = now
    thread = thread_factory(db=db, **kwargs)
    return thread, series


def test_min_post_interval_paces_the_catch_up(thread_factory, archive, fake_server, fake_clock):
    fake_server.min_post_interval_s = 45
    thread, series = _gap(thread_factory, archive, fake_server, fake_clock)
    thread.handle([])
    assert fake_server.posted_datetimes() == stamps(series[1:])
    posts = [r.at for r in fake_server.requests if r.method == "POST"]
    assert len(posts) == 2
    assert all(b - a >= 45 for a, b in zip(posts, posts[1:]))
    assert fake_clock.sleeps == [45]


def test_min_post_interval_cannot_make_the_thread_sleep_long(
    thread_factory, archive, fake_server, fake_clock
):
    fake_server.min_post_interval_s = 10**9
    thread, _series = _gap(thread_factory, archive, fake_server, fake_clock)
    thread.handle([])
    assert fake_clock.sleeps and max(fake_clock.sleeps) <= sm.POST_INTERVAL_MAX_S


def test_min_post_interval_cannot_make_the_thread_hammer(
    thread_factory, archive, fake_server, fake_clock
):
    fake_server.min_post_interval_s = 0
    thread, _series = _gap(thread_factory, archive, fake_server, fake_clock, days=6)
    thread.handle([])
    posts = [r.at for r in fake_server.requests if r.method == "POST"]
    assert len(posts) >= 3
    assert all(b - a >= sm.CATCHUP_PAUSE_S for a, b in zip(posts, posts[1:]))


def test_min_post_interval_paces_history_but_not_live(case_b_pacing, fake_server, fake_clock):
    thread = case_b_pacing
    history = [r.at for r in fake_server.requests if r.method == "POST"]
    assert len(history) >= 3
    assert all(b - a >= 120 for a, b in zip(history, history[1:]))
    # Live records go out as they arrive, without the server's catch-up pacing.
    assert thread.mode == sm.LIVE
    sleeps = len(fake_clock.sleeps)
    for _ in range(2):
        rec = make_series(int(fake_clock.t) + 60, 1)[0]
        thread.db.add(rec)
        fake_clock.t = rec["dateTime"] + 5
        thread.handle([rec])
        assert fake_server.posts[-1] == [sm.clean_record(rec)]
    assert len(fake_clock.sleeps) == sleeps


@pytest.fixture
def case_b_pacing(thread_factory, archive, fake_server, fake_clock):
    now = T0 + 400 * DAY
    t1 = now - DAY
    series = make_series(t1 - 5 * DAY, 6 * 288)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    fake_server.min_post_interval_s = 120
    fake_clock.t = now
    thread = thread_factory(db=db, backfill_days=365)
    thread.db = db
    thread.handle([])
    return thread


def test_new_fields_absent_is_0_2_0_pacing(thread_factory, archive, fake_server, fake_clock):
    fake_server.omit_compat = True
    thread, series = _gap(thread_factory, archive, fake_server, fake_clock, days=4)
    thread.handle([])
    assert fake_server.posted_datetimes() == stamps(series[1:])
    assert fake_clock.sleeps == [sm.CATCHUP_PAUSE_S] * 2
    assert thread.post_interval == sm.CATCHUP_PAUSE_S
    assert thread.mode == sm.LIVE


def _case_a(thread_factory, archive, fake_server, fake_clock, local, days=40, cap=None):
    now = T0 + 400 * DAY
    series = make_series(now - days * DAY, days * 24, step=3600)
    db = archive(series)
    fake_server.newest = None
    fake_server.backfill_max_days = cap
    fake_clock.t = now
    thread = thread_factory(db=db, backfill_days=local)
    return thread, series, now


def test_backfill_max_days_caps_case_a(thread_factory, archive, fake_server, fake_clock, caplog):
    thread, series, now = _case_a(thread_factory, archive, fake_server, fake_clock, 30, cap=10)
    thread.handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 10 * DAY]
    capped = [m for m in logs(caplog, logging.INFO) if "limits the history to 10 days" in m]
    assert len(capped) == 1
    assert thread.mode == sm.LIVE


def test_backfill_max_days_above_local_changes_nothing(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    thread, series, now = _case_a(thread_factory, archive, fake_server, fake_clock, 30, cap=50)
    thread.handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 30 * DAY]
    assert not [m for m in logs(caplog, logging.INFO) if "limits the history" in m]


@pytest.mark.parametrize("cap", [None, 0, -3, "10", True, 10.5, [10], {"days": 10}])
def test_backfill_max_days_invalid_is_no_cap(thread_factory, archive, fake_server, fake_clock, cap):
    thread, series, now = _case_a(thread_factory, archive, fake_server, fake_clock, 30, cap=cap)
    thread.handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 30 * DAY]


def test_backfill_max_days_absent_is_no_cap(thread_factory, archive, fake_server, fake_clock):
    thread, series, now = _case_a(thread_factory, archive, fake_server, fake_clock, 30)
    fake_server.omit_compat = True
    thread.handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 30 * DAY]


def test_backfill_max_days_caps_case_b(thread_factory, archive, fake_server, fake_clock):
    now = T0 + 400 * DAY
    t1 = now - 10 * DAY
    series = make_series(t1 - 30 * DAY, 40 * 24, step=3600)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    fake_server.backfill_max_days = 15
    fake_clock.t = now
    thread_factory(db=db, backfill_days=60).handle([])
    assert sorted(t for t in fake_server.stored if t < t1) == [
        t for t in stamps(series) if now - 15 * DAY < t < t1
    ]


def test_backfill_max_days_shrinks_during_case_b(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """History is under way (newest first); the server pauses the client and lowers the cap
    below where the history got to: at the next sync it stops there, and says so once."""
    now = T0 + 400 * DAY
    t1 = now - 2 * DAY
    series = make_series(t1 - 40 * DAY, 42 * 288)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    fake_clock.t = now
    count = [0]

    def throttle_third(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 3:
                fake_server.reply("POST", 429, error_body("throttled"), {"Retry-After": "60"})

    fake_server.before_reply = throttle_third
    thread = thread_factory(db=db, backfill_days=365)
    thread.handle([])
    assert thread.mode == sm.SYNC
    reached = min(fake_server.stored)
    assert reached < t1
    fake_server.backfill_max_days = 3  # two batches reached about 5.5 days back: stop there
    assert reached < now - 3 * DAY
    posted = len(fake_server.posts)
    resync(thread, fake_clock)
    assert thread.mode == sm.LIVE
    assert len(fake_server.posts) == posted
    assert min(fake_server.stored) == reached
    resync(thread, fake_clock)
    assert len(fake_server.posts) == posted
    capped = [m for m in logs(caplog, logging.INFO) if "limits the history to 3 days" in m]
    assert len(capped) == 1


def test_backfill_max_days_shrinks_during_case_a(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """A first start (oldest first) is under way at 300 days back; the cap drops to 30: the
    next sync jumps to 30 days back instead of sending the 270 days in between."""
    now = T0 + 400 * DAY
    series = make_series(now - 365 * DAY + 3600, 365 * 24 - 1, step=3600)
    db = archive(series)
    fake_server.newest = None
    fake_clock.t = now
    count = [0]

    def pause_third(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 3:
                fake_server.reply("POST", 503, b"", {"Retry-After": "120"})

    fake_server.before_reply = pause_third
    thread = thread_factory(db=db, backfill_days=365)
    thread.handle([])
    assert thread.mode == sm.SYNC
    sent = set(fake_server.posted_datetimes())
    fake_server.backfill_max_days = 30
    resync(thread, fake_clock)
    assert thread.mode == sm.LIVE
    later = [t for t in fake_server.posted_datetimes() if t not in sent]
    # Not even the third (paused) batch again: straight to the last 30 days.
    floor = int(fake_clock.t) - 30 * DAY
    assert [t for t in later if t <= floor] == []
    assert sorted(t for t in fake_server.stored if t > floor) == [
        t for t in stamps(series) if t > floor
    ]


@pytest.mark.parametrize("days, cap", [(5, 1), (60, 30)])
def test_backfill_max_days_never_shortens_the_outage_catch_up(
    thread_factory, archive, fake_server, fake_clock, days, cap
):
    """The cap is for history. After an outage the catch-up still covers backfill_days, or the
    records of the outage would never be sent (history only goes below the server's oldest)."""
    fake_server.backfill_max_days = cap
    thread, series = _gap(
        thread_factory, archive, fake_server, fake_clock, days=days, backfill_days=365
    )
    thread.handle([])
    assert fake_server.posted_datetimes() == stamps(series[1:])


def test_estimate_uses_the_server_pacing(thread_factory, archive, fake_server, fake_clock, caplog):
    fake_server.min_post_interval_s = 58
    thread, _series, _now = _case_a(thread_factory, archive, fake_server, fake_clock, 30, days=60)
    thread.handle([])
    started = [m for m in logs(caplog, logging.INFO) if "sending history from" in m]
    # 719 records: 2 requests, 58 s apart plus about a second each.
    assert len(started) == 1 and "about 118 seconds" in started[0]


# -- 3. client_unsupported -------------------------------------------------------------------


def test_classify_client_unsupported():
    assert sm.classify(403, "client_unsupported") == sm.Action(sm.BLOCK, sm.BLOCKED_RETRY_S)
    assert "client_unsupported" in sm.KNOWN_CODES


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_client_unsupported_blocks_with_server_text_and_update_hint(
    thread_factory, archive, fake_server, fake_clock, caplog, method
):
    series = make_series(T0, 3)
    db = archive(series)
    fake_server.seed([sm.clean_record(series[0])])
    fake_clock.t = series[-1]["dateTime"] + 60
    fake_server.reply(
        method, 403, error_body("client_unsupported", "Version 0.3.0 is retired; get 0.9.0.")
    )
    thread = thread_factory(db=db, log_failure=False)
    thread.handle([])
    assert thread.mode == sm.SYNC
    assert thread.not_before - fake_clock.now() == pytest.approx(sm.BLOCKED_RETRY_S)
    errors = logs(caplog, logging.ERROR)
    assert len(errors) == 1
    assert "Version 0.3.0 is retired; get 0.9.0." in errors[0]
    assert "Update the extension" in errors[0]
    assert "client_unsupported" in errors[0]
    assert sm.VERSION in errors[0]
    assert fake_server.stored.keys() == {series[0]["dateTime"]}


# -- 4. unknown 400 safety valve -------------------------------------------------------------


def refuse(fake_server, bad, code="brand_new_rule", body=None, every=False):
    """Answer HTTP 400 to every POST that holds one of the `bad` dateTimes (or every POST)."""
    bad = set(bad)

    def before(req):
        if req.get_method() != "POST":
            return
        records = json.loads(req.data.decode("utf-8"))["records"]
        if every or bad & set(stamps(records)):
            fake_server.reply(
                "POST", 400, body if body is not None else error_body(code, "no, not that")
            )

    fake_server.before_reply = before


def drive(thread, fake_clock, until):
    """Wake the thread at each end of pause until it is live, or the next wake-up would be at
    or after `until`."""
    while thread.mode != sm.LIVE:
        wake = max(fake_clock.t, thread.not_before)
        if wake >= until:
            break
        fake_clock.t = wake
        thread.handle([])


@pytest.fixture
def stuck(thread_factory, archive, fake_server, fake_clock):
    """The server holds the first of 8 records; the 7 others wait in the archive."""
    series = make_series(T0, 8)
    db = archive(series)
    fake_server.seed([sm.clean_record(series[0])])
    fake_clock.t = series[-1]["dateTime"] + 60
    thread = thread_factory(db=db)
    thread.series = series
    thread.db = db
    return thread


def skipped_logs(caplog):
    return [m for m in logs(caplog, logging.ERROR) if "; skipped, it will not be sent" in m]


def test_unknown_400_backs_off_for_24_hours(stuck, fake_server, fake_clock, caplog):
    bad = stuck.series[4]["dateTime"]
    refuse(fake_server, [bad])
    start = fake_clock.t
    drive(stuck, fake_clock, start + 23.5 * HOUR)
    assert stuck.mode == sm.SYNC
    assert stuck.cursor == stuck.series[0]["dateTime"]
    assert len(fake_server.stored) == 1
    posts = fake_server.posts
    assert len(posts) > 20
    assert all(stamps(p) == stamps(stuck.series[1:]) for p in posts)
    assert skipped_logs(caplog) == []


def test_unknown_400_after_24_hours_skips_only_the_refused_record(
    stuck, fake_server, fake_clock, caplog
):
    bad = stuck.series[4]["dateTime"]
    refuse(fake_server, [bad])
    start = fake_clock.t
    drive(stuck, fake_clock, start + 26 * HOUR)
    assert stuck.mode == sm.LIVE
    assert fake_clock.t - start >= 24 * HOUR
    assert sorted(fake_server.stored) == [t for t in stamps(stuck.series) if t != bad]
    assert stuck.cursor == stuck.series[-1]["dateTime"]
    skipped = skipped_logs(caplog)
    assert len(skipped) == 1 and str(bad) in skipped[0] and "brand_new_rule" in skipped[0]
    # The bisection costs at most 2n - 1 requests for the n records of the chunk.
    last_whole = max(i for i, p in enumerate(fake_server.posts) if len(p) == 7)
    assert len(fake_server.posts) - last_whole <= 2 * 7 - 1
    # Live data flows again.
    rec = make_series(stuck.series[-1]["dateTime"] + 300, 1)[0]
    stuck.db.add(rec)
    fake_clock.t = max(fake_clock.t, rec["dateTime"] + 5)
    stuck.handle([rec])
    assert rec["dateTime"] in fake_server.stored


def test_unknown_400_several_refused_records(stuck, fake_server, fake_clock, caplog):
    bad = [stuck.series[2]["dateTime"], stuck.series[6]["dateTime"]]
    refuse(fake_server, bad)
    drive(stuck, fake_clock, fake_clock.t + 26 * HOUR)
    assert stuck.mode == sm.LIVE
    assert sorted(fake_server.stored) == [t for t in stamps(stuck.series) if t not in bad]
    skipped = skipped_logs(caplog)
    assert len(skipped) == 2
    assert all(any(str(t) in m for m in skipped) for t in bad)


@pytest.mark.parametrize(
    "body",
    [
        b"<html>400 Bad Request</html>",
        b"",
        {"error": "bad request"},
        {"detail": "a plain string"},
        {"detail": {"message": "no code"}},
        {"detail": {"code": "Not A Code!", "message": "x"}},
    ],
)
def test_400_without_our_envelope_never_skips(stuck, fake_server, fake_clock, caplog, body):
    refuse(fake_server, [], body=body, every=True)
    drive(stuck, fake_clock, fake_clock.t + 72 * HOUR)
    assert stuck.mode == sm.SYNC
    assert len(fake_server.stored) == 1
    assert stuck.cursor == stuck.series[0]["dateTime"]
    assert all(len(p) == 7 for p in fake_server.posts)
    assert skipped_logs(caplog) == []


def test_unknown_400_refusing_everything_skips_nothing(stuck, fake_server, fake_clock, caplog):
    """A server that refuses every request (a server-side bug): nothing is ever skipped, the
    records stay in the archive, and the bisection is not repeated at every retry."""
    refuse(fake_server, [], every=True)
    start = fake_clock.t
    drive(stuck, fake_clock, start + 50 * HOUR)
    assert stuck.mode == sm.SYNC
    assert skipped_logs(caplog) == []
    assert len(fake_server.stored) == 1
    assert stuck.cursor == stuck.series[0]["dateTime"]
    assert any("accepted none of the records" in m for m in logs(caplog, logging.ERROR))
    # Two bisections in 50 h (at 24 h and 48 h), each well under 2n requests.
    small = [p for p in fake_server.posts if len(p) < 7]
    assert 0 < len(small) <= 2 * (2 * 7)


def test_unknown_400_refusing_everything_while_records_arrive(
    stuck, fake_server, fake_clock, caplog
):
    """Same, with new records every 5 minutes: none of them is skipped either (they were never
    refused for a day, and nothing was accepted)."""
    refuse(fake_server, [], every=True)
    start = fake_clock.t
    nxt = [stuck.series[-1]["dateTime"]]
    while fake_clock.t < start + 50 * HOUR:
        fake_clock.t = max(fake_clock.t, stuck.not_before)
        while nxt[0] + 300 <= fake_clock.t:
            nxt[0] += 300
            stuck.db.add(make_series(nxt[0], 1))
        stuck.handle([])
    assert skipped_logs(caplog) == []
    assert len(fake_server.stored) == 1
    assert stuck.cursor == stuck.series[0]["dateTime"]
    # Bounded: the bisection stops at the first refused record outside the stuck range.
    assert len(fake_server.posts) < 250


def test_unknown_400_record_refused_less_than_a_day_is_not_skipped(
    stuck, fake_server, fake_clock, caplog
):
    """A record that arrived after the first refusal and is refused too is not skipped by the
    bisection of the records refused for a day: it stops there and backs off. It is skipped
    later, once a record after it is accepted (the code is then known to refuse single
    records)."""
    first_bad = stuck.series[4]["dateTime"]
    late_bad = stuck.series[-1]["dateTime"] + 300
    refuse(fake_server, [first_bad, late_bad])
    start = fake_clock.t
    drive(stuck, fake_clock, start + 20 * HOUR)
    stuck.db.add(make_series(late_bad, 1))
    drive(stuck, fake_clock, start + 26 * HOUR)
    assert first_bad not in fake_server.stored
    assert stuck.cursor == late_bad - 300
    assert stuck.mode == sm.SYNC
    skipped = skipped_logs(caplog)
    assert len(skipped) == 1 and str(first_bad) in skipped[0]
    # A good record after it: once refused for a day, the late record is skipped too.
    stuck.db.add(make_series(late_bad + 300, 1))
    drive(stuck, fake_clock, start + 60 * HOUR)
    assert stuck.mode == sm.LIVE
    assert late_bad not in fake_server.stored and late_bad + 300 in fake_server.stored
    assert len(skipped_logs(caplog)) == 2


def test_unknown_400_clock_restarts_after_a_partial_success(stuck, fake_server, fake_clock, caplog):
    """23 h of refusals, then part of the chunk is accepted (after a 413 split): the rest
    starts a new day, it is not skipped at 24 h."""
    bad = stuck.series[6]["dateTime"]
    refuse(fake_server, [bad])
    start = fake_clock.t
    drive(stuck, fake_clock, start + 23 * HOUR)
    refuse_then = fake_server.before_reply
    once = []

    def split_once(req):
        if req.get_method() == "POST" and not once:
            once.append(1)
            fake_server.reply("POST", 413, error_body("too_many_records"))
            return
        refuse_then(req)

    fake_server.before_reply = split_once
    drive(stuck, fake_clock, start + 46 * HOUR)
    assert once
    assert stuck.series[1]["dateTime"] in fake_server.stored
    assert bad not in fake_server.stored
    assert skipped_logs(caplog) == []
    drive(stuck, fake_clock, start + 50 * HOUR)
    assert len(skipped_logs(caplog)) == 1


def test_unknown_400_valve_survives_a_pause(stuck, fake_server, fake_clock, caplog):
    """A 503 in the middle of the bisection: the next sync goes on with it, without another
    24 h wait."""
    bad = stuck.series[6]["dateTime"]
    refuse(fake_server, [bad])
    start = fake_clock.t
    drive(stuck, fake_clock, start + 23.9 * HOUR)
    assert stuck.mode == sm.SYNC
    refuse_then = fake_server.before_reply
    small = [0]

    def before(req):
        # The third request of the bisection (after one accepted) gets a 503, once.
        if req.get_method() == "POST":
            if len(json.loads(req.data.decode("utf-8"))["records"]) < 7:
                small[0] += 1
                if small[0] == 3:
                    fake_server.reply("POST", 503, b"")
                    return
        refuse_then(req)

    fake_server.before_reply = before
    drive(stuck, fake_clock, start + 30 * HOUR)
    assert small[0] > 3, "the 503 never happened inside the bisection"
    assert stuck.mode == sm.LIVE
    assert fake_clock.t < start + 25 * HOUR
    assert sorted(fake_server.stored) == [t for t in stamps(stuck.series) if t != bad]
    assert len(skipped_logs(caplog)) == 1


def test_unknown_400_valve_uses_a_monotonic_clock(
    archive, fake_server, fake_clock, make_client, monkeypatch
):
    """A wall clock jump (a Raspberry Pi without RTC syncing NTP at boot) is not 24 h of
    refusals. The thread is built as the service builds it: no clock override but now()."""
    import queue

    series = make_series(T0, 8)
    db = archive(series)
    fake_server.seed([sm.clean_record(series[0])])
    fake_clock.t = series[-1]["dateTime"] + 60
    mono = [1000.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: mono[0])
    thread = sm.SmartMixinThread(
        queue.Queue(),
        client=make_client(),
        manager_dict=db.manager_dict,
        reader=sm.ArchiveReader(db.manager_dict),
        now=fake_clock.now,
        sleep=fake_clock.sleep,
    )
    thread.startup()
    refuse(fake_server, [series[3]["dateTime"]])
    thread.handle([])
    assert thread.mode == sm.SYNC
    fake_clock.advance(3 * DAY)  # inside the 7-day catch-up window
    mono[0] += 120
    thread.handle([])
    assert thread.mode == sm.SYNC
    assert len(fake_server.stored) == 1
    # Known-good side: 24 h of the monotonic clock does open the valve.
    mono[0] += 24 * HOUR
    fake_clock.t = max(fake_clock.t, thread.not_before)
    thread.handle([])
    assert thread.mode == sm.LIVE
    assert len(fake_server.stored) == 7


def test_unknown_400_in_history_skips_only_the_refused_record(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    now = T0 + 400 * DAY
    t1 = now - DAY
    series = make_series(t1 - DAY, 2 * 288)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    fake_clock.t = now
    below = [t for t in stamps(series) if t < t1]
    bad = below[100]
    refuse(fake_server, [bad])
    thread = thread_factory(db=db, backfill_days=365)
    drive(thread, fake_clock, now + 26 * HOUR)
    assert thread.mode == sm.LIVE
    assert sorted(t for t in fake_server.stored if t < t1) == [t for t in below if t != bad]
    skipped = skipped_logs(caplog)
    assert len(skipped) == 1 and str(bad) in skipped[0]
    # Accepted history requests stay newest first, so the server's oldest never skips a hole.
    accepted = [p for p in fake_server.posts if bad not in stamps(p) and p[-1]["dateTime"] < t1]
    for newer, older in zip(accepted, accepted[1:]):
        assert older[-1]["dateTime"] < newer[0]["dateTime"]


def test_unknown_400_history_valve_survives_a_pause(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """History: a 503 after part of the bisection was accepted. The next sync reads a new
    batch below the accepted part; its head is still in the stuck range, so the bisection goes
    on without another day."""
    now = T0 + 400 * DAY
    t1 = now - DAY
    series = make_series(t1 - 3 * DAY, 4 * 288)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    fake_clock.t = now
    below = [t for t in stamps(series) if t < t1]
    bad = below[-400]  # in the first (newest) batch of 500, in its older half
    refuse(fake_server, [bad])
    thread = thread_factory(db=db, backfill_days=365)
    drive(thread, fake_clock, now + 23.9 * HOUR)
    refuse_then = fake_server.before_reply
    small = [0]

    def before(req):
        if req.get_method() == "POST":
            if len(json.loads(req.data.decode("utf-8"))["records"]) < 500:
                small[0] += 1
                if small[0] == 2:  # after the newer half was accepted
                    fake_server.reply("POST", 503, b"")
                    return
        refuse_then(req)

    fake_server.before_reply = before
    drive(thread, fake_clock, now + 30 * HOUR)
    assert small[0] > 2
    assert thread.mode == sm.LIVE
    assert fake_clock.t < now + 25 * HOUR
    assert sorted(t for t in fake_server.stored if t < t1) == [t for t in below if t != bad]
    assert len(skipped_logs(caplog)) == 1


def test_unknown_400_history_clock_not_reset_by_live_posts(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """While a history chunk is stuck, new live records are accepted at each sync: that must
    not restart the 24 h of the history chunk."""
    now = T0 + 400 * DAY
    t1 = now - DAY
    series = make_series(t1 - DAY, 2 * 288)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    fake_clock.t = now
    below = [t for t in stamps(series) if t < t1]
    bad = below[-3]
    refuse(fake_server, [bad])
    thread = thread_factory(db=db, backfill_days=365)
    nxt = [series[-1]["dateTime"]]
    while thread.mode != sm.LIVE and fake_clock.t < now + 26 * HOUR:
        fake_clock.t = max(fake_clock.t, thread.not_before)
        while nxt[0] + 300 <= fake_clock.t:
            nxt[0] += 300
            db.add(make_series(nxt[0], 1))
        thread.handle([])
    assert thread.mode == sm.LIVE
    assert bad not in fake_server.stored
    assert len(skipped_logs(caplog)) == 1


# -- 5. success-body tolerance ---------------------------------------------------------------


@pytest.fixture
def live(thread_factory, archive, fake_server, fake_clock):
    series = make_series(T0, 40)
    db = archive(series[:1])
    fake_server.newest = None
    fake_clock.t = T0 + 30
    thread = thread_factory(db=db)
    thread.handle([])
    thread.handle([series[0]])
    assert thread.cursor == T0 and thread.mode == sm.LIVE
    thread.series = series
    thread.db = db
    return thread


def send(thread, fake_clock, i):
    rec = thread.series[i]
    thread.db.add(rec)
    fake_clock.t = max(fake_clock.t, rec["dateTime"] + 5)
    thread.handle([rec])
    return rec


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"null",
        b"[1, 2, 3]",
        b'"accepted"',
        b"\xff\xfe",
        {},
        {"saved": 1, "dupes": 0},
        {"stored": "1", "duplicates": None, "issues": "none"},
        {"stored": 1.0, "duplicates": [], "issues": {"field": "outTemp"}},
        {"stored": True, "duplicates": -1, "issues": [None, 1, "x", []]},
        {"stored": 10**30, "issues": [{"field": None, "reason": None, "count": "3"}]},
        {"stored": 1, "issues": [{"field": {"a": 1}, "reason": ["b"], "count": 1e300}]},
        {"stored": 1, "refused_invalid": "2", "refused_future": None, "issues": [{}] * 50},
    ],
)
def test_success_body_never_crashes_or_blocks(live, fake_server, fake_clock, caplog, body):
    fake_server.reply("POST", 200, body)
    rec = send(live, fake_clock, 1)
    assert live.cursor == rec["dateTime"]
    assert live.mode == sm.LIVE
    assert logs(caplog, logging.ERROR) == []
    rec = send(live, fake_clock, 2)
    assert live.cursor == rec["dateTime"]
    assert fake_server.posts[-1] == [sm.clean_record(rec)]


def test_non_json_success_warns_at_most_once_an_hour(live, fake_server, fake_clock, caplog):
    fake_server.reply("POST", 200, b"OK", times=3)
    send(live, fake_clock, 1)
    send(live, fake_clock, 2)
    warned = [m for m in logs(caplog, logging.WARNING) if "not JSON" in m]
    assert len(warned) == 1
    fake_clock.advance(HOUR)
    send(live, fake_clock, 20)
    assert len([m for m in logs(caplog, logging.WARNING) if "not JSON" in m]) == 2


# -- review fixes ----------------------------------------------------------------------------


def test_pace_bounded_when_the_wall_clock_goes_back(thread_factory, fake_server, fake_clock):
    fake_server.min_post_interval_s = 30
    thread = thread_factory()
    thread._read_state()
    thread._last_post_at = fake_clock.now() + 7 * DAY  # the clock was set back a week
    thread._pace(live=False)
    assert fake_clock.sleeps and max(fake_clock.sleeps) <= 30


def test_notice_no_double_period(thread_factory, archive, fake_server, caplog):
    fake_server.client = _outdated(message="Please update.")
    thread_factory(db=archive()).handle([])
    notices = [m for m in logs(caplog, logging.WARNING) if "Please update" in m]
    assert len(notices) == 1 and ".." not in notices[0]


def test_cap_logged_again_after_being_lifted(thread_factory, caplog):
    thread = thread_factory(backfill_days=365)
    for cap in (10, 10, None, 10):
        thread.backfill_cap = cap
        thread._history_days()
    assert len([m for m in logs(caplog, logging.INFO) if "limits the history to 10" in m]) == 2


def test_unknown_400_clock_is_per_stuck_range(stuck, fake_server, fake_clock, caplog):
    """20 h of unknown 400s, then the server refuses those records for good (invalid_payload):
    the cursor moves on. Newer records refused with an unknown 400 get their own 24 h; they do
    not inherit the clock of the records before them."""
    refuse(fake_server, [], every=True)
    start = fake_clock.t
    drive(stuck, fake_clock, start + 20 * HOUR)
    fake_server.before_reply = None
    fake_server.reply("POST", 400, error_body("invalid_payload", "gone"))
    fake_clock.t = max(fake_clock.t, stuck.not_before)
    stuck.handle([])
    assert stuck.cursor == stuck.series[-1]["dateTime"]
    assert stuck.mode == sm.LIVE
    newer = make_series(stuck.series[-1]["dateTime"] + 300, 4)
    stuck.db.add(newer)
    refuse(fake_server, [newer[1]["dateTime"]])
    posts = len(fake_server.posts)
    stuck.handle(newer)
    assert stuck.mode == sm.SYNC
    drive(stuck, fake_clock, start + 30 * HOUR)
    assert stuck.mode == sm.SYNC
    assert skipped_logs(caplog) == []
    # Not even a bisection yet: every retry is the whole chunk.
    assert all(len(p) == len(newer) for p in fake_server.posts[posts:])
    drive(stuck, fake_clock, start + 50 * HOUR)
    assert stuck.mode == sm.LIVE
    assert len(skipped_logs(caplog)) == 1


def _healthy(thread_factory, archive, fake_server, fake_clock, n):
    series = make_series(T0, n)
    db = archive(series[:1])
    fake_server.newest = None
    fake_clock.t = T0 + 30
    thread = thread_factory(db=db)
    thread.handle([])
    return thread, db, series


def _run_live(thread, db, fake_clock, records):
    for rec in records:
        db.add(rec)
        fake_clock.t = max(fake_clock.t, rec["dateTime"] + 5)
        if thread.mode != sm.LIVE:
            fake_clock.t = max(fake_clock.t, thread.not_before)
        thread.handle([rec])


@pytest.mark.parametrize("failure", ["500", "html", "transport"])
def test_daily_state_failure_keeps_live_uploads(
    thread_factory, archive, fake_server, fake_clock, caplog, failure
):
    """Only /state is broken (POSTs work): the daily read must not stop live uploads, and is
    tried again hourly, not at every record."""
    import urllib.error

    thread, db, series = _healthy(thread_factory, archive, fake_server, fake_clock, 2 * 288)
    for _ in range(100):
        if failure == "500":
            fake_server.reply("GET", 500, b"")
        elif failure == "html":
            fake_server.reply("GET", 200, b"<html>maintenance</html>")
        else:
            fake_server.fail("GET", urllib.error.URLError(ConnectionRefusedError("refused")))
    _run_live(thread, db, fake_clock, series)
    assert sorted(fake_server.stored) == stamps(series)
    assert thread.mode == sm.LIVE
    gets = len(fake_server.gets) - 1
    assert 2 <= gets <= 26  # from 24 h on, once an hour
    assert logs(caplog, logging.WARNING) == [] and logs(caplog, logging.ERROR) == []


def test_daily_state_read_uses_a_monotonic_clock(
    archive, fake_server, fake_clock, make_client, monkeypatch
):
    import queue

    series = make_series(T0, 3)
    db = archive(series[:1])
    fake_server.newest = None
    fake_clock.t = T0 + 30
    mono = [0.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: mono[0])
    thread = sm.SmartMixinThread(
        queue.Queue(),
        client=make_client(),
        manager_dict=db.manager_dict,
        reader=sm.ArchiveReader(db.manager_dict),
        now=fake_clock.now,
        sleep=fake_clock.sleep,
    )
    thread.startup()
    thread.handle([])
    assert len(fake_server.gets) == 1
    fake_clock.advance(3 * DAY)  # NTP sets the wall clock
    mono[0] += 600
    db.add(series[1])
    thread.handle([series[1]])
    assert len(fake_server.gets) == 1
    mono[0] += DAY
    db.add(series[2])
    thread.handle([series[2]])
    assert len(fake_server.gets) == 2
    assert sorted(fake_server.stored) == stamps(series[1:])


def test_recurring_refusal_one_minute_station_keeps_up(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """A 1-minute station whose records are refused once an hour with the same unknown code:
    after the first day, each new refusal is isolated at once, so the station keeps up."""
    thread, db, series = _healthy(thread_factory, archive, fake_server, fake_clock, 1)
    start = series[0]["dateTime"]
    records = make_series(start + 60, 3 * 1440, step=60)
    bad = {r["dateTime"] for r in records if r["dateTime"] % 3600 == 0}
    refuse(fake_server, bad)
    _run_live(thread, db, fake_clock, records)
    last = records[-1]["dateTime"]
    assert thread.cursor >= last - 3600
    good = [t for t in stamps(records) if t not in bad and t <= thread.cursor]
    assert sorted(t for t in fake_server.stored if t > start) == good
    assert not bad & set(fake_server.stored)
    # A record is skipped only once refused for a day, or once its code is proven.
    assert len(skipped_logs(caplog)) == len([t for t in bad if t <= thread.cursor])


def test_unknown_400_skip_logged_when_a_pause_follows(stuck, fake_server, fake_clock, caplog):
    """A refused record is passed by an accepted one, then a 503 stops the bisection: the
    passed record is logged as skipped (once), not lost silently."""
    bad = stuck.series[2]["dateTime"]
    refuse(fake_server, [bad])
    start = fake_clock.t
    drive(stuck, fake_clock, start + 23.9 * HOUR)
    refuse_then = fake_server.before_reply
    seen = []

    def before(req):
        if req.get_method() == "POST":
            n = len(json.loads(req.data.decode("utf-8"))["records"])
            if n == 4 and not seen:  # the second half, after [s1] [s2] [s3]
                seen.append(1)
                fake_server.reply("POST", 503, b"")
                return
        refuse_then(req)

    fake_server.before_reply = before
    while not seen and fake_clock.t < start + 26 * HOUR:  # up to the 503, whatever the jitter
        fake_clock.t = max(fake_clock.t, stuck.not_before)
        stuck.handle([])
    assert seen
    assert stuck.mode == sm.SYNC
    assert stuck.cursor >= stuck.series[3]["dateTime"]
    skipped = skipped_logs(caplog)
    assert len(skipped) == 1 and str(bad) in skipped[0]
    drive(stuck, fake_clock, start + 30 * HOUR)
    assert stuck.mode == sm.LIVE
    assert len(skipped_logs(caplog)) == 1
    assert sorted(fake_server.stored) == [t for t in stamps(stuck.series) if t != bad]


def test_unknown_400_bisection_bounded_when_nothing_is_accepted(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """A 300-record backlog refused as a whole for a day, then record by record: the
    bisection gives up after VALVE_MAX_UNPROVEN refused records with none accepted."""
    series = make_series(T0, 301)
    db = archive(series)
    fake_server.seed([sm.clean_record(series[0])])
    fake_clock.t = series[-1]["dateTime"] + 60
    thread = thread_factory(db=db)
    refuse(fake_server, [], every=True)
    start = fake_clock.t
    drive(thread, fake_clock, start + 30 * HOUR)
    small = [p for p in fake_server.posts if len(p) < 300]
    assert 0 < len(small) <= 2 * sm.VALVE_MAX_UNPROVEN + 10
    assert skipped_logs(caplog) == []
    assert len(fake_server.stored) == 1


def test_pace_honours_stop_with_a_slow_server(thread_factory, fake_clock):
    thread = thread_factory()
    thread._last_post_at = fake_clock.now() - 60  # the last request took longer than the gap
    thread.stop_event.set()
    with pytest.raises(sm.Pause):
        thread._pace(live=False)


def test_proven_code_then_refusing_everything_backs_off_for_a_day(
    stuck, fake_server, fake_clock, caplog
):
    """A code proven to refuse single records, then the server refuses everything with it:
    one bisection, then the 24 h rule again, not a bisection at every retry."""
    stuck._proven["brand_new_rule"] = stuck._mono()
    refuse(fake_server, [], every=True)
    start = fake_clock.t
    drive(stuck, fake_clock, start + 20 * HOUR)
    small = [p for p in fake_server.posts if len(p) < 7]
    assert 0 < len(small) <= 2 * 7
    assert "brand_new_rule" not in stuck._proven
    assert skipped_logs(caplog) == []
    assert len([m for m in logs(caplog, logging.ERROR) if "accepted none" in m]) == 1


def test_single_record_still_refused_logs_no_error(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """The last record is refused and nothing comes after it (the station went offline):
    no daily ERROR about the server accepting nothing, and the record is not skipped."""
    series = make_series(T0, 2)
    db = archive(series)
    fake_server.seed([sm.clean_record(series[0])])
    fake_clock.t = series[-1]["dateTime"] + 60
    thread = thread_factory(db=db)
    refuse(fake_server, [series[1]["dateTime"]])
    drive(thread, fake_clock, fake_clock.t + 50 * HOUR)
    assert thread.mode == sm.SYNC
    assert not [m for m in logs(caplog, logging.ERROR) if "accepted none" in m]
    assert skipped_logs(caplog) == []
    assert thread.cursor == series[0]["dateTime"]
