"""The StdRESTful service: binding, queueing a copy, shutdown (plan §2)."""

import logging
import time

import pytest
import weewx

from helpers import (
    KEY,
    KEY_PREFIX,
    T0,
    FakeEngine,
    FakeOpener,
    FakeServer,
    make_config,
    make_series,
)
from user import smartmixin as sm


@pytest.fixture
def server(monkeypatch):
    srv = FakeServer()
    srv.newest = None
    monkeypatch.setattr(sm.SmartMixinClient, "_build_opener", staticmethod(lambda: FakeOpener(srv)))
    return srv


@pytest.fixture
def service_config(tmp_path, archive):
    db = archive()

    def make(**section):
        section.setdefault("key", KEY)
        return make_config(section, root=str(tmp_path), db_path=db.path)

    make.db = db
    return make


def _wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_service_binds_and_starts_thread(server, service_config):
    engine = FakeEngine()
    svc = sm.SmartMixin(engine, service_config())
    try:
        assert engine.bindings == [(weewx.NEW_ARCHIVE_RECORD, svc.new_archive_record)]
        thread = svc.archive_thread
        assert isinstance(thread, sm.SmartMixinThread)
        assert thread.daemon is True
        assert thread.name == "SmartMixin"
        assert thread.is_alive()
    finally:
        svc.shutDown()
    assert not svc.archive_thread.is_alive()


def test_startup_info_line(server, service_config, caplog):
    svc = sm.SmartMixin(FakeEngine(), service_config(exclude_fields="lightning_distance"))
    svc.shutDown()
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.name == "user.smartmixin" and r.levelno == logging.INFO
    ]
    line = [m for m in infos if sm.DEFAULT_SERVER_URL in m]
    assert line, infos
    assert KEY_PREFIX in line[0]
    assert "lightning_distance" in line[0]
    assert "history: up to 365 days" in line[0]


def test_record_queued_is_a_copy(server, service_config):
    svc = sm.SmartMixin(FakeEngine(), service_config())
    svc.shutDown()  # thread gone: the queue can be inspected
    while not svc.archive_queue.empty():  # the shutdown sentinel may still be there
        svc.archive_queue.get_nowait()
    record = make_series(T0, 1)[0]
    svc.new_archive_record(weewx.Event(weewx.NEW_ARCHIVE_RECORD, record=record))
    record["outTemp"] = -99.0
    queued = svc.archive_queue.get_nowait()
    assert queued is not record
    assert queued["outTemp"] == 40.0


def test_end_to_end_live_post(server, service_config):
    svc = sm.SmartMixin(FakeEngine(), service_config())
    try:
        assert _wait_for(lambda: svc.archive_thread.mode == sm.LIVE)
        record = make_series(int(time.time()) - 300, 1)[0]
        service_config.db.add(record)
        svc.new_archive_record(
            weewx.Event(weewx.NEW_ARCHIVE_RECORD, record=record, origin="hardware")
        )
        assert _wait_for(lambda: record["dateTime"] in server.stored)
        assert server.requests[-1].unredirected["Authorization"] == "Bearer " + KEY
    finally:
        svc.shutDown()


def test_shutdown_stops_thread_quickly(server, service_config):
    svc = sm.SmartMixin(FakeEngine(), service_config())
    assert _wait_for(lambda: svc.archive_thread.mode == sm.LIVE)
    started = time.time()
    svc.shutDown()
    assert not svc.archive_thread.is_alive()
    assert time.time() - started < 2.0
    assert svc.archive_thread.stop_event.is_set()


def test_disabled_service_has_no_thread_and_shuts_down(server, service_config):
    engine = FakeEngine()
    svc = sm.SmartMixin(engine, service_config(enable="false"))
    assert engine.bindings == []
    assert getattr(svc, "archive_thread", None) is None
    svc.shutDown()
    assert server.requests == []


def test_skip_upload_service_makes_no_requests(server, service_config):
    svc = sm.SmartMixin(FakeEngine(), service_config(skip_upload="true"))
    try:
        assert _wait_for(lambda: svc.archive_thread.mode == sm.LIVE)
    finally:
        svc.shutDown()
    assert server.requests == []


def test_thread_gets_settings(server, service_config):
    svc = sm.SmartMixin(
        FakeEngine(), service_config(exclude_fields="ET, UV", timeout="30", log_success="false")
    )
    try:
        thread = svc.archive_thread
        assert thread.exclude == frozenset({"ET", "UV"})
        assert thread.log_success is False
        assert thread.client.timeout == 30
        assert thread.manager_dict["table_name"] == "archive"
        assert KEY not in repr(thread.client)
        assert thread.backfill_days == 365
    finally:
        svc.shutDown()


@pytest.mark.parametrize(
    "section, expected",
    [({"backfill_days": "30"}, 30), ({"backfill": "false", "backfill_days": "30"}, None)],
)
def test_thread_gets_backfill(server, service_config, section, expected):
    svc = sm.SmartMixin(FakeEngine(), service_config(**section))
    try:
        assert svc.archive_thread.backfill_days == expected
    finally:
        svc.shutDown()


def test_key_guard_catches_a_leak(no_key_in_logs):
    """Known-bad case for the autouse guard: a logged key must be detected."""
    import helpers

    logging.getLogger("user.smartmixin").debug("oops %s", KEY.upper())
    with pytest.raises(AssertionError):
        helpers.assert_no_key(no_key_in_logs.records)
    no_key_in_logs.records.clear()  # let this test's own teardown pass
