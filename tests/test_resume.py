"""The archive is the queue, /state is the cursor (plan §0, §4). Real SQLite archive."""

import collections
import logging
import queue
import threading
import time
import urllib.error

import pytest

from helpers import T0, FakeServer, error_body, make_series
from user import smartmixin as sm

LOGGER = "user.smartmixin"
DAY = 86400


def logs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == level]


def clean(records):
    return [sm.clean_record(r, frozenset(), None) for r in records]


def deliver(thread, db, fake_clock, records):
    """StdArchive stores the records, then our callback queues them, then the thread wakes."""
    db.add(records)
    fake_clock.t = max(fake_clock.t, records[-1]["dateTime"] + 5)
    thread.handle(records)


def test_normal_running_one_post_per_record(thread_factory, archive, fake_server, fake_clock):
    history = make_series(T0 - 10 * 300, 10)
    db = archive(history)
    fake_server.newest = None
    fake_clock.t = T0
    thread = thread_factory(db=db)
    thread.handle([])
    assert [r.method for r in fake_server.requests] == ["GET"]
    assert thread.mode == sm.LIVE
    for rec in make_series(T0, 3):
        deliver(thread, db, fake_clock, [rec])
        assert fake_server.posts[-1] == clean([rec])
    assert len(fake_server.posts) == 3


def test_outage_then_recovery(thread_factory, archive, fake_server, fake_clock):
    series = make_series(T0, 6)
    db = archive()
    fake_server.newest = None
    fake_clock.t = T0 - 60
    thread = thread_factory(db=db)
    thread.handle([])
    deliver(thread, db, fake_clock, series[:1])  # accepted
    fake_server.reply("POST", 503, b"", headers={"Retry-After": "900"}, times=3)

    deliver(thread, db, fake_clock, series[1:2])  # failure 1 (live)
    assert thread.mode == sm.SYNC
    deliver(thread, db, fake_clock, series[2:3])  # arrives while paused: discarded, archived
    assert len(fake_server.posts) == 2

    for _ in range(2):  # failures 2 and 3: the catch-up itself fails
        fake_clock.t = thread.not_before
        thread.handle([])
    db.add(series[3:5])
    fake_clock.t = max(thread.not_before, series[4]["dateTime"] + 5)
    thread.handle([])  # recovery: GET /state, then one catch-up batch
    assert thread.mode == sm.LIVE
    methods = [r.method for r in fake_server.requests]
    assert methods == ["GET", "POST", "POST", "GET", "POST", "GET", "POST", "GET", "POST"]
    catch_up = fake_server.posts[-1]
    assert [r["dateTime"] for r in catch_up] == [r["dateTime"] for r in series[1:5]]
    deliver(thread, db, fake_clock, series[5:6])  # live again
    assert fake_server.posts[-1] == clean(series[5:6])
    assert sorted(fake_server.stored) == [r["dateTime"] for r in db.all()]
    assert all(n == 1 for n in fake_server.post_counts.values())  # accepted once each


def test_first_live_post_fails_before_anything_accepted(
    thread_factory, archive, fake_server, fake_clock
):
    """newest is null and the very first live post fails: the record must still go out."""
    series = make_series(T0, 3)
    db = archive()
    fake_server.newest = None
    fake_clock.t = T0 - 60
    thread = thread_factory(db=db)
    thread.handle([])
    assert thread.cursor is None
    fake_server.reply("POST", 503, b"")
    deliver(thread, db, fake_clock, series[:1])
    assert thread.mode == sm.SYNC
    db.add(series[1:])
    fake_clock.t = max(thread.not_before, series[-1]["dateTime"] + 5)
    thread.handle([])
    assert fake_server.posted_datetimes()[-3:] == [r["dateTime"] for r in series]
    assert sorted(fake_server.stored) == [r["dateTime"] for r in series]


def test_large_gap_in_batches_of_500(thread_factory, archive, fake_server, fake_clock):
    series = make_series(T0, 1201)
    db = archive(series)
    fake_server.newest = T0
    fake_clock.t = series[-1]["dateTime"] + 60
    thread = thread_factory(db=db)
    thread.handle([])
    assert [len(p) for p in fake_server.posts] == [500, 500, 200]
    sent = fake_server.posted_datetimes()
    assert sent == [r["dateTime"] for r in series[1:]]
    assert fake_clock.sleeps == [sm.CATCHUP_PAUSE_S, sm.CATCHUP_PAUSE_S]
    assert thread.mode == sm.LIVE
    assert thread.cursor == series[-1]["dateTime"]


def test_catch_up_summary_logged(thread_factory, archive, fake_server, fake_clock, caplog):
    series = make_series(T0, 5)
    db = archive(series)
    fake_server.newest = T0
    fake_clock.t = series[-1]["dateTime"] + 60
    thread_factory(db=db).handle([])
    assert any("caught up 4 records" in m for m in logs(caplog, logging.INFO))


def test_server_limit_lower_than_ours(thread_factory, archive, fake_server, fake_clock):
    series = make_series(T0, 6)
    db = archive(series)
    fake_server.newest = T0
    fake_server.max_records = 2
    fake_clock.t = series[-1]["dateTime"] + 60
    thread_factory(db=db).handle([])
    assert [len(p) for p in fake_server.posts] == [2, 2, 1]


def test_server_newest_ahead_jumps_forward(thread_factory, archive, fake_server, fake_clock):
    series = make_series(T0, 10)
    db = archive()
    fake_server.newest = None
    fake_clock.t = T0 - 60
    thread = thread_factory(db=db)
    thread.handle([])
    deliver(thread, db, fake_clock, series[:1])
    fake_server.reply("POST", 503, b"")
    deliver(thread, db, fake_clock, series[1:2])
    db.add(series[2:])
    fake_server.newest = series[6]["dateTime"]  # someone else got further
    fake_clock.t = max(thread.not_before, series[-1]["dateTime"] + 5)
    thread.handle([])
    assert fake_server.posts[-1] == clean(series[7:])
    assert thread.cursor == series[-1]["dateTime"]


def test_skipped_batch_never_reposted(thread_factory, archive, fake_server, fake_clock):
    series = make_series(T0, 12)
    db = archive(series[:11])
    fake_server.newest = T0
    fake_clock.t = series[10]["dateTime"] + 5
    fake_server.reply("POST", 400, error_body("invalid_payload"))
    thread = thread_factory(db=db)
    thread.handle([])  # resume batch refused for good
    assert thread.cursor == series[10]["dateTime"]
    assert fake_server.newest == T0  # the server still says T0
    fake_server.reply("POST", 503, b"")
    deliver(thread, db, fake_clock, series[11:12])
    fake_clock.t = thread.not_before
    thread.handle([])  # sync: newest (T0) is older than our cursor
    assert fake_server.posts[-1] == clean(series[11:12])
    times_posted = collections.Counter(fake_server.posted_datetimes())
    assert all(times_posted[r["dateTime"]] == 1 for r in series[1:11])


def test_401_then_fixed(thread_factory, archive, fake_server, fake_clock, caplog):
    series = make_series(T0, 8)
    db = archive(series[:2])
    fake_server.newest = T0
    fake_clock.t = series[1]["dateTime"] + 5
    fake_server.reply("GET", 401, error_body("unknown_key"), times=2)
    thread = thread_factory(db=db)
    thread.handle([])
    assert len(logs(caplog, logging.ERROR)) == 1
    for rec in series[2:5]:  # live records while blocked: archived, discarded from the queue
        db.add(rec)
        fake_clock.t = rec["dateTime"] + 5
        thread.handle([rec])
    assert [r.method for r in fake_server.requests] == ["GET"]
    fake_clock.t = thread.not_before
    thread.handle([])  # the hourly probe, still refused
    assert [r.method for r in fake_server.requests] == ["GET", "GET"]
    assert len(logs(caplog, logging.ERROR)) == 2
    db.add(series[5:])
    fake_clock.t = thread.not_before
    thread.handle([])  # key fixed on the server side: catch up from newest
    assert [r.method for r in fake_server.requests] == ["GET", "GET", "GET", "POST"]
    assert fake_server.posts[-1] == clean(series[1:])
    assert thread.mode == sm.LIVE


def test_kill_switch_then_resume(thread_factory, archive, fake_server, fake_clock, caplog):
    series = make_series(T0, 3)
    db = archive()
    fake_server.newest = None
    fake_clock.t = T0 - 60
    thread = thread_factory(db=db)
    thread.handle([])
    deliver(thread, db, fake_clock, series[:1])
    fake_server.reply(
        "POST", 503, error_body("push_stations_disabled"), headers={"Retry-After": "3600"}
    )
    deliver(thread, db, fake_clock, series[1:2])
    assert thread.not_before - fake_clock.now() == pytest.approx(3600)
    deliver(thread, db, fake_clock, series[2:3])  # paused: no request
    assert len(fake_server.requests) == 3
    fake_clock.t = thread.not_before
    thread.handle([])
    assert fake_server.posts[-1] == clean(series[1:3])
    assert thread.mode == sm.LIVE


@pytest.mark.parametrize("code, retry_after", [("too_many_failures", "600"), ("throttled", "60")])
def test_429_waits(thread_factory, archive, fake_server, fake_clock, code, retry_after):
    db = archive()
    fake_server.reply("GET", 429, error_body(code), headers={"Retry-After": retry_after})
    thread = thread_factory(db=db)
    thread.handle([])
    assert thread.not_before - fake_clock.now() == pytest.approx(int(retry_after))
    fake_clock.advance(int(retry_after) - 1)
    thread.handle([])
    assert len(fake_server.requests) == 1
    fake_clock.advance(1)
    thread.handle([])
    assert len(fake_server.requests) == 2


def test_records_arriving_during_catch_up_not_posted_twice(
    thread_factory, archive, fake_server, fake_clock
):
    series = make_series(T0, 6)
    db = archive(series[:4])
    fake_server.newest = T0
    fake_server.max_records = 2
    fake_clock.t = series[3]["dateTime"] + 5
    arrived = []

    def new_record_during_pause(_seconds):
        if not arrived:
            rec = series[4]
            db.add(rec)
            fake_clock.t = max(fake_clock.t, rec["dateTime"] + 5)
            arrived.append(rec)

    fake_clock.on_sleep = new_record_during_pause
    thread = thread_factory(db=db)
    thread.handle([])
    thread.handle(arrived)  # its live event, queued during the catch-up
    deliver(thread, db, fake_clock, series[5:6])
    assert fake_server.posted_datetimes() == [r["dateTime"] for r in series[1:]]
    assert all(n == 1 for n in fake_server.post_counts.values())


def test_startup_resumes_after_newest(thread_factory, archive, fake_server, fake_clock):
    now = T0 + 6 * 3600
    series = make_series(now - 4 * 3600, 48)  # 4 h of 5-min records
    db = archive(series)
    fake_server.newest = now - 2 * 3600
    fake_clock.t = now
    thread = thread_factory(db=db)
    thread.handle([])
    expected = [r["dateTime"] for r in series if r["dateTime"] > now - 2 * 3600]
    assert fake_server.posted_datetimes() == expected
    assert thread.mode == sm.LIVE


def test_startup_newest_null_posts_nothing_old(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    series = make_series(T0, 48)
    db = archive(series)
    fake_server.newest = None
    fake_clock.t = series[-1]["dateTime"] + 60
    thread = thread_factory(db=db, backfill_days=None)  # backfill = false
    thread.handle([])
    assert fake_server.posts == []
    assert thread.mode == sm.LIVE
    assert thread.cursor is None
    rec = make_series(series[-1]["dateTime"] + 300, 1)
    deliver(thread, db, fake_clock, rec)
    assert fake_server.posts == [clean(rec)]


def test_startup_newest_older_than_seven_days(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    now = T0 + 9 * DAY
    series = make_series(now - 8 * DAY - 3600, 8 * 24 + 1, step=3600)  # hourly, 8 days
    db = archive(series)
    fake_server.newest = series[0]["dateTime"]
    fake_clock.t = now
    thread = thread_factory(db=db, backfill_days=None)  # backfill = false: 7 days
    thread.handle([])
    floor = now - sm.RESUME_MAX_DAYS * DAY
    expected = [r["dateTime"] for r in series if r["dateTime"] > floor]
    assert fake_server.posted_datetimes() == expected
    assert any("7 days" in m for m in logs(caplog, logging.INFO))
    assert sm.RESUME_MAX_DAYS == 7


def test_clock_skew_warning(thread_factory, archive, fake_server, fake_clock, caplog):
    fake_server.server_time_offset = -400
    thread_factory(db=archive()).handle([])
    warnings = logs(caplog, logging.WARNING)
    assert len(warnings) == 1 and "clock" in warnings[0] and "NTP" in warnings[0]


def test_no_clock_warning_within_tolerance(thread_factory, archive, fake_server, caplog):
    fake_server.server_time_offset = 200
    thread_factory(db=archive()).handle([])
    assert logs(caplog, logging.WARNING) == []


def test_skip_upload_makes_no_network_calls(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    db = archive()
    thread = thread_factory(db=db, skip_upload=True)
    thread.handle([])
    for rec in make_series(T0, 3):
        deliver(thread, db, fake_clock, [rec])
    assert fake_server.requests == []
    assert len([m for m in logs(caplog, logging.INFO) if "would post 1 record" in m]) == 3


def test_exception_in_a_step_is_logged_and_survived(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    series = make_series(T0, 3)
    db = archive(series)
    fake_server.newest = T0
    fake_clock.t = series[-1]["dateTime"] + 5
    reader = sm.ArchiveReader(db.manager_dict)
    real = reader.read_after
    calls = []

    def flaky(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("disk I/O error")
        return real(*args)

    reader.read_after = flaky
    thread = thread_factory(db=db, reader=reader)
    thread.handle([])
    assert any("disk I/O error" in m for m in logs(caplog, logging.ERROR))
    assert thread.mode == sm.SYNC
    assert thread.not_before > fake_clock.now()
    fake_clock.t = thread.not_before
    thread.handle([])
    assert fake_server.posted_datetimes() == [r["dateTime"] for r in series[1:]]


# -- the real loop, real threads, real time --------------------------------------------------


def _real_thread(make_client, server, db, q):
    thread = sm.SmartMixinThread(
        q,
        client=make_client(server=server),
        manager_dict=db.manager_dict,
        reader=sm.ArchiveReader(db.manager_dict),
    )
    thread.start()
    return thread


def _wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_sentinel_during_long_pause_exits_fast(make_client, archive):
    server = FakeServer()
    server.reply("GET", 401, error_body("unknown_key"))
    q = queue.Queue()
    thread = _real_thread(make_client, server, archive(), q)
    assert _wait_for(lambda: len(server.requests) == 1)
    assert thread.not_before - time.time() > 3000
    started = time.time()
    q.put(None)
    thread.join(1.0)
    assert not thread.is_alive()
    assert time.time() - started < 1.0


def test_run_loop_posts_and_survives_unexpected_errors(make_client, archive):
    server = FakeServer()
    server.newest = None
    db = archive()
    q = queue.Queue()
    thread = _real_thread(make_client, server, db, q)
    assert _wait_for(lambda: thread.mode == sm.LIVE)
    boom = threading.Event()

    def explode(req):
        if not boom.is_set():
            boom.set()
            raise ValueError("unexpected")

    server.before_reply = explode
    now = int(time.time()) - 600
    recs = make_series(now, 2)
    db.add(recs[:1])
    q.put(dict(recs[0]))
    assert _wait_for(boom.is_set)
    assert thread.is_alive()
    q.put(None)
    thread.join(2.0)
    assert not thread.is_alive()


def test_collect_drains_a_burst(thread_factory):
    thread = thread_factory(startup=False)
    for rec in make_series(T0, 600):
        thread.queue.put(rec)
    items, stop = thread._collect(0)
    assert (len(items), stop) == (sm.MAX_RECORDS, False)
    items, stop = thread._collect(0)
    assert (len(items), stop) == (100, False)
    assert thread._collect(0) == ([], False)


def test_collect_stops_on_sentinel(thread_factory):
    thread = thread_factory(startup=False)
    thread.queue.put(make_series(T0, 1)[0])
    thread.queue.put(None)
    items, stop = thread._collect(0)
    assert stop is True


def test_stop_event_interrupts_catch_up(make_client, archive):
    server = FakeServer()
    now = int(time.time())
    series = make_series(now - 1200 * 300, 1200)
    db = archive(series)
    server.newest = series[0]["dateTime"]
    q = queue.Queue()
    thread = _real_thread(make_client, server, db, q)
    assert _wait_for(lambda: len(server.posts) >= 1)
    thread.stop_event.set()
    q.put(None)
    thread.join(1.0)
    assert not thread.is_alive()
    assert len(server.posts) < 3


# -- review fixes ----------------------------------------------------------------------------


def test_backoff_grows_while_state_answers_and_post_fails(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """GET /state keeps answering 200 while every POST fails: the backoff must still grow to
    30 min, and after 24 h of failing an ERROR must be logged."""
    series = make_series(T0, 3)
    db = archive(series)
    fake_server.newest = T0
    fake_clock.t = series[-1]["dateTime"] + 5
    fake_server.reply("POST", 503, b"", times=100000)
    thread = thread_factory(db=db)
    start = fake_clock.t
    waits = []
    for _ in range(2000):  # bounded: a bug must fail the test, not hang it
        if fake_clock.t - start >= 25 * 3600:
            break
        thread.handle([])
        assert thread.mode == sm.SYNC
        waits.append(thread.not_before - fake_clock.t)
        fake_clock.t = thread.not_before
    for got, want in zip(waits, [60, 120, 240, 480, 960, 1800, 1800]):
        assert want * 0.9 <= got <= want * 1.1, waits[:8]
    assert len(fake_server.posts) < 80
    assert any("failing for" in m for m in logs(caplog, logging.ERROR))


@pytest.mark.parametrize("failure", ["network", "429"])
def test_new_station_first_state_fails_nothing_lost(
    thread_factory, archive, fake_server, fake_clock, failure
):
    """A new station (newest null) whose first /state fails: records archived during the
    pause, and those of the wake-up that runs the sync, must all be sent."""
    db = archive()
    fake_server.newest = None
    fake_clock.t = T0 - 60
    if failure == "network":
        fake_server.fail("GET", urllib.error.URLError("dns not ready"), times=3)
    else:
        fake_server.reply(
            "GET", 429, error_body("throttled"), headers={"Retry-After": "600"}, times=2
        )
    thread = thread_factory(db=db)
    thread.handle([])
    assert thread.mode == sm.SYNC and thread.cursor is None
    series = make_series(T0, 6)
    for rec in series[:4]:
        deliver(thread, db, fake_clock, [rec])
    fake_clock.t = max(fake_clock.t, thread.not_before)
    thread.handle([])
    for rec in series[4:]:
        deliver(thread, db, fake_clock, [rec])
    assert sorted(fake_server.stored) == [r["dateTime"] for r in series]


def test_existing_station_first_state_fails_resumes_from_newest(
    thread_factory, archive, fake_server, fake_clock
):
    """Startup /state fails on a station SmartMixin knows (newest 2 h back) and a live record
    is discarded during the pause: the catch-up must still start at newest, not at that
    record."""
    now = T0 + 6 * 3600
    history = make_series(now - 2 * 3600, 24)  # up to now - 300
    db = archive(history)
    fake_server.newest = history[0]["dateTime"]
    fake_clock.t = now
    fake_server.fail("GET", urllib.error.URLError("network is unreachable"))
    thread = thread_factory(db=db)
    thread.handle([])
    rec = make_series(now, 1)
    deliver(thread, db, fake_clock, rec)  # paused: discarded from the queue
    fake_clock.t = max(fake_clock.t, thread.not_before)
    thread.handle([])
    expected = [r["dateTime"] for r in history[1:] + rec]
    assert fake_server.posted_datetimes() == expected


def test_records_ahead_of_host_clock_caught_up(thread_factory, archive, fake_server, fake_clock):
    """The station logger runs 10 min ahead of the host: records archived during an outage
    carry dateTime = host now + 600 and must be caught up (server accepts up to 1 h ahead)."""
    ahead = 600
    db = archive()
    fake_server.newest = None
    fake_clock.t = T0 - 60
    thread = thread_factory(db=db)
    thread.handle([])
    series = make_series(T0, 8)

    def arrive(rec):
        db.add([rec])
        fake_clock.t = rec["dateTime"] - ahead + 5
        thread.handle([rec])

    arrive(series[0])
    fake_server.reply("POST", 503, b"", headers={"Retry-After": "60"})
    arrive(series[1])
    for rec in series[2:5]:
        arrive(rec)
    thread.handle([])
    for rec in series[5:]:
        arrive(rec)
    assert sorted(fake_server.stored) == [r["dateTime"] for r in series]


def test_live_post_drops_non_archive_fields(thread_factory, archive, fake_server, fake_clock):
    """With the archive columns known, loop-only fields of the live event record (dayRain,
    hourRain, rain24...) are not posted."""
    db = archive()
    fake_server.newest = None
    thread = thread_factory(db=db)
    thread.handle([])
    rec = make_series(T0, 1)[0]
    db.add(rec)
    fake_clock.t = T0 + 5
    thread.handle([dict(rec, dayRain=0.3, hourRain=0.1, rain24=0.5, interval=5.0)])
    posted = fake_server.posts[-1][0]
    for name in ("dayRain", "hourRain", "rain24"):
        assert name not in posted
    assert posted == clean([rec])[0]
