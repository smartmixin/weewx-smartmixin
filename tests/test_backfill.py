"""History backfill (EXT-2, ext2-plan §2 and §4). Real SQLite archive, fake server, fake clock.

Case A: SmartMixin has nothing from the station (`newest` null): history is sent oldest first
from `now - backfill_days`, through the forward catch-up, before going live.
Case B: the archive holds records older than the server's `oldest`: they are sent newest first,
below `oldest`, after the forward catch-up, with a live top-up every 300 s.
"""

import collections
import logging
import queue
import time

import pytest
import weewx.manager

from helpers import T0, FakeServer, error_body, make_series
from user import smartmixin as sm

LOGGER = "user.smartmixin"
DAY = 86400


def logs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == level]


def stamps(records):
    return [r["dateTime"] for r in records]


def history_posts(server, below):
    """The POSTs whose records are all older than `below`, in request order."""
    return [p for p in server.posts if p and p[-1]["dateTime"] < below]


def assert_newest_first(posts):
    for batch in posts:
        assert stamps(batch) == sorted(stamps(batch)), "a request is not ascending inside"
    for newer, older in zip(posts, posts[1:]):
        assert older[-1]["dateTime"] < newer[0]["dateTime"], "requests are not newest first"


@pytest.fixture
def case_b(thread_factory, archive, fake_server, fake_clock):
    """The server holds [T1, newest]; the archive starts `days_below` days before T1."""

    def make(days_below=30, step=300, backfill_days=60, behind=24, exclude=frozenset()):
        now = T0 + 400 * DAY
        t1 = now - 10 * DAY
        series = make_series(t1 - days_below * DAY, (days_below + 10) * DAY // step, step=step)
        db = archive(series)
        held = [r for r in series if r["dateTime"] >= t1]
        fake_server.seed(sm.clean_record(r) for r in held[: len(held) - behind])
        fake_clock.t = now
        thread = thread_factory(db=db, backfill_days=backfill_days, exclude=exclude)
        thread.series = series
        thread.t1 = t1
        thread.floor = int(now) - backfill_days * DAY
        thread.db = db
        return thread

    return make


# -- case A ----------------------------------------------------------------------------------


def test_case_a_sends_the_window_oldest_first_then_live(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    now = T0 + 400 * DAY
    series = make_series(now - 40 * DAY, 40 * 288)
    db = archive(series)
    fake_server.newest = None
    fake_clock.t = now
    thread = thread_factory(db=db, backfill_days=30)
    thread.handle([])
    floor = int(now) - 30 * DAY
    expected = [t for t in stamps(series) if t > floor]
    assert fake_server.posted_datetimes() == expected
    sizes = [len(p) for p in fake_server.posts]
    assert all(n == sm.MAX_RECORDS for n in sizes[:-1]) and sizes[-1] <= sm.MAX_RECORDS
    assert fake_clock.sleeps == [sm.CATCHUP_PAUSE_S] * (len(sizes) - 1)
    assert [r.method for r in fake_server.requests][0] == "GET"
    assert thread.mode == sm.LIVE
    started = [m for m in logs(caplog, logging.INFO) if "sending history from" in m]
    assert len(started) == 1 and "oldest first" in started[0]
    assert "%d records" % len(expected) in started[0]
    # Then live: the next record goes out on its own.
    rec = make_series(series[-1]["dateTime"] + 300, 1)
    db.add(rec)
    fake_clock.t = rec[0]["dateTime"] + 5
    thread.handle(rec)
    assert fake_server.posts[-1] == [sm.clean_record(rec[0])]


def test_case_a_restart_resumes_from_newest_not_seven_days(
    thread_factory, archive, fake_server, fake_clock
):
    """Interrupted case A: newest is 200 days back. With backfill on, the resume window is
    backfill_days, so the run continues from newest, with no duplicates."""
    now = T0 + 400 * DAY
    series = make_series(now - 365 * DAY + 3600, 365 * 24 - 1, step=3600)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] <= now - 200 * DAY)
    fake_clock.t = now
    thread = thread_factory(db=db, backfill_days=365)
    thread.handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 200 * DAY]
    assert all(n == 1 for n in fake_server.post_counts.values())
    assert sorted(fake_server.stored) == stamps(series)
    assert thread.mode == sm.LIVE


def test_resume_window_is_backfill_days(thread_factory, archive, fake_server, fake_clock):
    """newest 10 days old: with backfill on, the 10 days are caught up (not 7)."""
    now = T0 + 400 * DAY
    series = make_series(now - 12 * DAY, 12 * 24, step=3600)
    db = archive(series)
    fake_server.seed(sm.clean_record(r) for r in series if r["dateTime"] <= now - 10 * DAY)
    fake_clock.t = now
    thread_factory(db=db, backfill_days=365).handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 10 * DAY]


def test_case_a_floor_never_before_2000(thread_factory, archive, fake_server, fake_clock):
    """The server refuses records before 2000-01-01: the floor is clamped there."""
    y2k = 946684800
    series = make_series(y2k - 5 * DAY, 15 * 24, step=3600)
    db = archive(series)
    fake_server.newest = None
    fake_clock.t = y2k + 10 * DAY
    thread_factory(db=db, backfill_days=3650).handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > y2k]


def test_case_a_empty_archive_goes_live(thread_factory, archive, fake_server, fake_clock, caplog):
    fake_server.newest = None
    thread = thread_factory(db=archive(), backfill_days=365)
    thread.handle([])
    assert fake_server.posts == []
    assert thread.mode == sm.LIVE
    assert not [m for m in logs(caplog, logging.INFO) if "sending history" in m]


# -- case B ----------------------------------------------------------------------------------


def test_case_b_forward_first_then_history_newest_first(case_b, fake_server, caplog):
    thread = case_b()
    newest_before = fake_server.newest
    thread.handle([])
    posts = fake_server.posts
    # The forward catch-up goes first: everything after newest.
    forward = [t for t in stamps(thread.series) if t > newest_before]
    assert stamps(posts[0]) == forward
    history = posts[1:]
    assert history == history_posts(fake_server, thread.t1)
    assert_newest_first(history)
    sent = sorted(t for batch in history for t in stamps(batch))
    assert sent == [t for t in stamps(thread.series) if thread.floor < t < thread.t1]
    assert all(n == 1 for n in fake_server.post_counts.values())
    assert thread.mode == sm.LIVE
    assert thread.cursor == thread.series[-1]["dateTime"]
    started = [m for m in logs(caplog, logging.INFO) if "sending history from" in m]
    assert len(started) == 1 and "newest first" in started[0]
    assert "%d records" % len(sent) in started[0]
    done = [m for m in logs(caplog, logging.INFO) if "history sent" in m]
    assert len(done) == 1 and "%d records" % len(sent) in done[0]


def test_case_b_restart_after_two_batches(case_b, fake_server, fake_clock, thread_factory):
    thread = case_b()
    t1 = thread.t1

    def stop_after_two(_seconds):
        if len(history_posts(fake_server, t1)) >= 2:
            thread.stop_event.set()

    fake_clock.on_sleep = stop_after_two
    thread.handle([])
    assert len(history_posts(fake_server, t1)) == 2
    fake_clock.on_sleep = None
    again = thread_factory(db=thread.db, backfill_days=60)
    again.handle([])
    history = history_posts(fake_server, t1)
    assert_newest_first(history)
    assert all(n == 1 for n in fake_server.post_counts.values()), "a batch was re-posted"
    assert sorted(t for t in fake_server.stored if t < t1) == [
        t for t in stamps(thread.series) if thread.floor < t < t1
    ]


def _record_size():
    rec = sm.clean_record(make_series(T0, 1)[0])
    return len(sm.encode_record(rec))


def test_case_b_pause_mid_batch_leaves_no_hole(case_b, fake_server, fake_clock, monkeypatch):
    # One 500-record batch makes 3 requests.
    monkeypatch.setattr(sm, "MAX_BODY_BYTES", 14 + 200 * (_record_size() + 1))
    thread = case_b(days_below=5, behind=0)
    t1 = thread.t1
    count = [0]

    def fail_second(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 2:
                fake_server.reply("POST", 503, b"", headers={"Retry-After": "120"})

    fake_server.before_reply = fail_second
    thread.handle([])
    first_batch = history_posts(fake_server, t1)
    assert len(first_batch) == 2
    assert_newest_first(first_batch)
    assert thread.mode == sm.SYNC
    fake_clock.t = thread.not_before
    thread.handle([])
    assert thread.mode == sm.LIVE
    assert sorted(t for t in fake_server.stored if t < t1) == [
        t for t in stamps(thread.series) if thread.floor < t < t1
    ]
    # The first chunk went through before the pause and was not posted again.
    assert all(fake_server.post_counts[t] == 1 for t in stamps(first_batch[0]))


def test_case_b_413_splits_newer_half_first(case_b, fake_server):
    thread = case_b(days_below=1, behind=0)
    fake_server.reply("POST", 413, error_body("too_many_records"))
    thread.handle([])
    posts = fake_server.posts
    whole = stamps(posts[0])
    assert stamps(posts[1]) == whole[len(whole) // 2 :]
    assert stamps(posts[2]) == whole[: len(whole) // 2]
    assert sorted(t for t in fake_server.stored if t < thread.t1) == [
        t for t in stamps(thread.series) if thread.floor < t < thread.t1
    ]


def test_case_b_refused_batch_skipped_and_run_continues(case_b, fake_server, caplog):
    thread = case_b(days_below=5, behind=0)  # 1440 records below T1: 3 batches
    fake_server.reply("POST", 400, error_body("invalid_payload"))
    thread.handle([])
    history = history_posts(fake_server, thread.t1)
    assert len(history) == 3
    below = [t for t in stamps(thread.series) if thread.floor < t < thread.t1]
    assert sorted(t for t in fake_server.stored if t < thread.t1) == below[: len(below) - 500]
    assert any("invalid_payload" in m for m in logs(caplog, logging.ERROR))
    assert thread.mode == sm.LIVE


def test_case_b_refused_oldest_batch_not_reposted_in_process(
    case_b, fake_server, fake_clock, thread_factory
):
    thread = case_b(days_below=3, behind=0)  # 864 records below T1: 500 + 364
    count = [0]

    def refuse_second(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 2:
                fake_server.reply("POST", 400, error_body("invalid_payload"))

    fake_server.before_reply = refuse_second
    thread.handle([])
    assert len(history_posts(fake_server, thread.t1)) == 2
    posted = len(fake_server.posts)
    # Another sync in the same process (after any pause): the refused batch is below the
    # server's oldest, but is not sent again.
    thread.mode = sm.SYNC
    thread.handle([])
    assert len(fake_server.posts) == posted
    # After a restart it is sent once more (documented: one request per restart).
    thread_factory(db=thread.db, backfill_days=60).handle([])
    assert len(fake_server.posts) == posted + 1


@pytest.mark.parametrize(
    "status, code, wait, probes",
    [(429, "throttled", 60, 0), (401, "unknown_key", sm.BLOCKED_RETRY_S, 1)],
)
def test_case_b_pause_then_resume_without_gap(
    case_b, fake_server, fake_clock, status, code, wait, probes
):
    thread = case_b(days_below=5, behind=0)
    count = [0]

    def fail_second(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 2:
                fake_server.reply("POST", status, error_body(code))

    fake_server.before_reply = fail_second
    thread.handle([])
    assert thread.not_before - fake_clock.now() == pytest.approx(wait, rel=0.1)
    if probes:  # still refused at the hourly probe, /state only
        fake_server.reply("GET", status, error_body(code))
        fake_clock.t = thread.not_before
        before = len(fake_server.requests)
        thread.handle([])
        assert [r.method for r in fake_server.requests[before:]] == ["GET"]
        assert thread.not_before - fake_clock.now() == pytest.approx(wait, rel=0.1)
    fake_clock.t = thread.not_before
    before = len(fake_server.requests)
    thread.handle([])
    assert fake_server.requests[before].method == "GET"
    assert thread.mode == sm.LIVE
    assert sorted(t for t in fake_server.stored if t < thread.t1) == [
        t for t in stamps(thread.series) if thread.floor < t < thread.t1
    ]


def test_oldest_at_or_below_floor_reads_nothing(case_b, fake_server, monkeypatch):
    thread = case_b(backfill_days=5, behind=0)  # floor is above T1 - 30 d
    fake_server.oldest = thread.floor - DAY
    calls = []
    for name in ("read_before", "count"):
        real = getattr(sm.ArchiveReader, name)

        def spy(self, *args, _real=real, _name=name):
            calls.append(_name)
            return _real(self, *args)

        monkeypatch.setattr(sm.ArchiveReader, name, spy)
    fake_server.stored = {t: r for t, r in fake_server.stored.items() if t >= thread.t1}
    posted = len(fake_server.posts)
    thread.handle([])
    assert calls == []
    assert len(fake_server.posts) == posted


def test_archive_starting_after_oldest_one_read_no_post(case_b, fake_server, monkeypatch):
    thread = case_b(days_below=0, behind=0)  # the archive starts at T1
    fake_server.oldest = thread.t1 - 20 * DAY  # older data, from somewhere else
    calls = []
    for name in ("read_before", "count"):
        real = getattr(sm.ArchiveReader, name)

        def spy(self, *args, _real=real, _name=name):
            calls.append(_name)
            return _real(self, *args)

        monkeypatch.setattr(sm.ArchiveReader, name, spy)
    thread.handle([])
    assert len(calls) == 1
    assert fake_server.posts == []
    assert thread.mode == sm.LIVE


def test_oldest_missing_skips_case_b_with_one_info(case_b, fake_server, fake_clock, caplog):
    thread = case_b(behind=0)
    fake_server.omit_oldest = True
    thread.handle([])
    assert fake_server.posts == []
    assert thread.mode == sm.LIVE
    thread.mode = sm.SYNC
    thread.handle([])
    notes = [m for m in logs(caplog, logging.INFO) if "does not report its oldest" in m]
    assert len(notes) == 1


def test_oldest_missing_case_a_still_works(thread_factory, archive, fake_server, fake_clock):
    now = T0 + 400 * DAY
    series = make_series(now - 3 * DAY, 3 * 24, step=3600)
    db = archive(series)
    fake_server.newest = None
    fake_server.omit_oldest = True
    fake_clock.t = now
    thread_factory(db=db, backfill_days=2).handle([])
    assert fake_server.posted_datetimes() == [t for t in stamps(series) if t > now - 2 * DAY]


def test_backfill_off_no_case_b(case_b, fake_server, thread_factory):
    thread = case_b(behind=0)
    off = thread_factory(db=thread.db)  # backfill_days=None: EXT-1
    off.handle([])
    assert fake_server.posts == []


# -- live during case B ----------------------------------------------------------------------


def test_live_top_up_within_300_s_once(case_b, fake_server, fake_clock):
    thread = case_b(days_below=11, behind=0)  # 3168 records below T1: 7 batches
    db = thread.db
    arrived = []

    def tick(_seconds):
        fake_clock.advance(98)  # 100 s between batches
        if not arrived:
            rec = make_series(int(fake_clock.t) - 5, 1)[0]
            db.add(rec)
            arrived.append((rec, fake_clock.t))

    fake_clock.on_sleep = tick
    thread.handle([])
    rec, at = arrived[0]
    sent = [
        r.at
        for r in fake_server.requests
        if r.method == "POST" and rec["dateTime"] in stamps(_records(r))
    ]
    assert len(sent) == 1
    assert sent[0] - at <= sm.TOPUP_EVERY_S
    # Its live event comes later from the queue: not posted again.
    thread.handle([rec])
    assert fake_server.post_counts[rec["dateTime"]] == 1
    history = history_posts(fake_server, thread.t1)
    assert sorted(t for b in history for t in stamps(b)) == [
        t for t in stamps(thread.series) if thread.floor < t < thread.t1
    ]


def _records(request):
    import json

    return json.loads(request.data.decode("utf-8"))["records"]


# -- configuration effects -------------------------------------------------------------------


def test_raising_backfill_days_sends_exactly_the_extra_days(
    thread_factory, archive, fake_server, fake_clock
):
    now = T0 + 400 * DAY
    series = make_series(now - 70 * DAY, 70 * 24, step=3600)
    db = archive(series)
    fake_server.newest = None
    fake_clock.t = now
    thread_factory(db=db, backfill_days=30).handle([])
    first_run = set(fake_server.posted_datetimes())
    assert first_run == {t for t in stamps(series) if t > now - 30 * DAY}
    posts_before = len(fake_server.posts)
    fake_clock.advance(60)
    thread_factory(db=db, backfill_days=60).handle([])
    extra = [t for batch in fake_server.posts[posts_before:] for t in stamps(batch)]
    floor = int(fake_clock.t) - 60 * DAY
    assert sorted(extra) == [t for t in stamps(series) if floor < t < min(first_run)]
    assert all(n == 1 for n in fake_server.post_counts.values())


def test_exclude_fields_and_body_cap_apply_to_history(case_b, fake_server):
    thread = case_b(days_below=3, behind=0, exclude=frozenset({"lightning_distance"}))
    thread.handle([])
    history = history_posts(fake_server, thread.t1)
    assert history
    assert all("lightning_distance" not in r for batch in history for r in batch)
    assert all(len(r.data) <= sm.MAX_BODY_BYTES for r in fake_server.requests if r.data)


def test_pacing_stays_under_the_server_limit(case_b, fake_server):
    """The server allows 60 requests per minute per key, /state included. History batches
    are 2 s apart; with a server that answers instantly (the worst case), a minute holds 30
    batches plus at most one /state and one live top-up."""
    thread = case_b(days_below=60, step=300, backfill_days=365)
    thread.handle([])
    assert len(history_posts(fake_server, thread.t1)) == 60 * 288 // sm.MAX_RECORDS + 1
    times = [r.at for r in fake_server.requests]
    worst = max(sum(1 for t in times if start <= t < start + 60) for start in times)
    assert worst <= 32
    assert worst < 60


# -- archive reads ---------------------------------------------------------------------------


def test_read_before_uses_limit_and_is_ascending(archive, monkeypatch):
    series = make_series(T0, 50)
    db = archive(series)
    seen = []
    real = weewx.manager.Manager.genSql

    def spy(self, sql, sqlargs=()):
        rows = list(real(self, sql, sqlargs))
        seen.append((sql, tuple(sqlargs), len(rows)))
        return iter(rows)

    monkeypatch.setattr(weewx.manager.Manager, "genSql", spy)
    reader = sm.ArchiveReader(db.manager_dict)
    got = reader.read_before(T0, series[30]["dateTime"], 10)
    assert stamps(got) == stamps(series[20:30])
    reads = [s for s in seen if "LIMIT" in s[0]]
    assert len(reads) == 1 and reads[0][2] <= 10 and reads[0][1][-1] == 10
    assert reader.count(T0, series[30]["dateTime"]) == 29


def test_read_before_drops_repeated_datetimes(archive, monkeypatch):
    series = make_series(T0, 5)
    db = archive(series)
    real = weewx.manager.Manager.genSql

    def doubled(self, sql, sqlargs=()):
        for row in real(self, sql, sqlargs):
            yield row
            if "LIMIT" in sql:
                yield row

    monkeypatch.setattr(weewx.manager.Manager, "genSql", doubled)
    got = sm.ArchiveReader(db.manager_dict).read_before(0, T0 + DAY, 100)
    assert stamps(got) == stamps(series)


# -- stop and dry run ------------------------------------------------------------------------


def test_stop_during_history_exits_fast(make_client, archive):
    now = int(time.time())
    t1 = now - DAY
    series = make_series(t1 - 60 * DAY, 61 * 288)
    db = archive(series)
    server = FakeServer()
    server.seed(sm.clean_record(r) for r in series if r["dateTime"] >= t1)
    q = queue.Queue()
    thread = sm.SmartMixinThread(
        q,
        client=make_client(server=server),
        manager_dict=db.manager_dict,
        reader=sm.ArchiveReader(db.manager_dict),
        backfill_days=365,
    )
    thread.start()
    deadline = time.time() + 5
    while time.time() < deadline and not history_posts(server, t1):
        time.sleep(0.01)
    assert history_posts(server, t1)
    started = time.time()
    thread.stop_event.set()
    q.put(None)
    thread.join(1.0)
    assert not thread.is_alive()
    assert time.time() - started < 1.0
    assert len(history_posts(server, t1)) < 5


def test_skip_upload_no_network_and_says_so(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    series = make_series(T0, 50)
    db = archive(series)
    fake_clock.t = series[-1]["dateTime"] + 60
    thread = thread_factory(db=db, skip_upload=True, backfill_days=365)
    thread.handle([])
    assert fake_server.requests == []
    assert thread.mode == sm.LIVE
    assert any("not simulated" in m for m in logs(caplog, logging.INFO))


def test_history_counts_reach_the_progress_log(case_b, fake_server, caplog):
    """Progress every 20 batches when log_success."""
    thread = case_b(days_below=40, step=300, backfill_days=365, behind=0)  # 11520: 24 batches
    thread.handle([])
    progress = [m for m in logs(caplog, logging.INFO) if "history:" in m and "so far" in m]
    assert len(progress) == 1


def test_post_counts_helper_sanity(case_b, fake_server):
    """Known-good / known-bad check of the no-hole assertion used above."""
    thread = case_b(days_below=2, behind=0)
    thread.handle([])
    expected = [t for t in stamps(thread.series) if thread.floor < t < thread.t1]
    got = sorted(t for t in fake_server.stored if t < thread.t1)
    assert got == expected
    del fake_server.stored[expected[len(expected) // 2]]
    assert sorted(t for t in fake_server.stored if t < thread.t1) != expected
    assert isinstance(fake_server.post_counts, collections.Counter)


# -- review fixes ----------------------------------------------------------------------------


def _max_per_minute(server):
    times = [r.at for r in server.requests]
    return max(sum(1 for t in times if start <= t < start + 60) for start in times)


def test_pacing_with_two_chunks_per_batch(case_b, fake_server, monkeypatch):
    """A full wview_extended record is about 3.5 kB, so a 500-record batch needs 2 requests
    under the 1 MB cap. The pause must come between requests, not only between batches."""
    monkeypatch.setattr(sm, "MAX_BODY_BYTES", 14 + 260 * (_record_size() + 1))
    thread = case_b(days_below=60, step=300, backfill_days=365)
    thread.handle([])
    assert len(history_posts(fake_server, thread.t1)) >= 60 * 288 // 260
    assert _max_per_minute(fake_server) <= 32


def test_pacing_413_cascade(case_b, fake_server):
    """A proxy answering 413 to everything above one record: the split cascade is paced."""
    thread = case_b(days_below=1, behind=0)

    def too_large(req):
        if req.get_method() == "POST" and req.data.count(b'"dateTime"') > 1:
            fake_server.reply("POST", 413, b"")

    fake_server.before_reply = too_large
    thread.handle([])
    assert len(fake_server.posts) > 100
    assert _max_per_minute(fake_server) <= 32


def test_case_a_refused_batch_not_resent_as_history(
    thread_factory, archive, fake_server, fake_clock
):
    """Case A: batch 1 refused, batch 2 accepted, batch 3 paused. After the pause, the server's
    oldest is batch 2: batch 1 is below it but must not be sent again as case B history."""
    now = T0 + 400 * DAY
    series = make_series(now - 5 * DAY, 5 * 288)
    db = archive(series)
    fake_server.newest = None
    fake_clock.t = now
    count = [0]

    def script(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 1:
                fake_server.reply("POST", 400, error_body("invalid_payload"))
            elif count[0] == 3:
                fake_server.reply("POST", 503, b"")

    fake_server.before_reply = script
    thread = thread_factory(db=db, backfill_days=4)
    thread.handle([])
    assert thread.mode == sm.SYNC
    fake_clock.t = thread.not_before
    thread.handle([])
    assert thread.mode == sm.LIVE
    first_batch = stamps(fake_server.posts[0])
    # Count requests, not stores: the refused batch is never stored.
    sent = collections.Counter(fake_server.posted_datetimes())
    assert all(sent[t] == 1 for t in first_batch)


def test_case_a_first_post_fails_logs_stay_case_a(
    thread_factory, archive, fake_server, fake_clock, caplog
):
    """The first case-A request fails: the next sync is still case A for the log (no 'the
    last record SmartMixin has is from ...', no 'oldest' note), and the history goes out."""
    now = T0 + 400 * DAY
    series = make_series(now - 3 * DAY, 3 * 24, step=3600)
    db = archive(series)
    fake_server.newest = None
    fake_server.omit_oldest = True
    fake_clock.t = now
    fake_server.reply("POST", 503, b"")
    thread = thread_factory(db=db, backfill_days=2)
    thread.handle([])
    fake_clock.t = thread.not_before
    thread.handle([])
    infos = logs(caplog, logging.INFO)
    assert not [m for m in infos if "the last record SmartMixin has" in m]
    assert not [m for m in infos if "does not report its oldest" in m]
    assert len([m for m in infos if "sending history from" in m]) == 2
    floor = int(fake_clock.t) - 2 * DAY
    assert sorted(fake_server.stored) == [t for t in stamps(series) if t > floor]


def test_case_b_start_line_once_per_process(case_b, fake_server, fake_clock, caplog):
    thread = case_b(days_below=5, behind=0)
    fake_server.reply("POST", 200, {"stored": 500})  # first batch fine
    count = [0]

    def fail_second(req):
        if req.get_method() == "POST":
            count[0] += 1
            if count[0] == 2:
                fake_server.reply("POST", 503, b"")

    fake_server.before_reply = fail_second
    thread.handle([])
    fake_clock.t = thread.not_before
    thread.handle([])
    assert thread.mode == sm.LIVE
    assert len([m for m in logs(caplog, logging.INFO) if "sending history from" in m]) == 1
