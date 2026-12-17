"""Shared fixtures. Puts the repository's bin/ on sys.path so `import user.smartmixin` works
the way it does under weewxd (WeeWX appends the parent of USER_DIR to sys.path)."""

import logging
import os
import socket
import sys

import pytest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(TESTS_DIR)
BIN_DIR = os.path.join(REPO_DIR, "bin")
sys.path.insert(0, BIN_DIR)
sys.path.insert(0, TESTS_DIR)

import user  # noqa: E402

# WeeWX 4.x ships bin/user/__init__.py, which makes `user` a regular package that would hide
# ours (a namespace portion). Make sure our bin/user is searched too.
_our_user_dir = os.path.join(BIN_DIR, "user")
if _our_user_dir not in list(user.__path__):
    user.__path__.append(_our_user_dir)

import weewx  # noqa: E402

import helpers  # noqa: E402
from helpers import (  # noqa: E402
    KEY,
    Archive,
    FakeClock,
    FakeOpener,
    FakeServer,
    assert_no_key,
    load_fixture,
)

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests may only talk to 127.0.0.1 / ::1."""
    real_connect = socket.socket.connect
    real_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOOPBACK:
            raise AssertionError("test tried to connect to %r" % (address,))
        return real_connect(self, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host not in _LOOPBACK and host is not None:
            raise AssertionError("test tried to resolve %r" % (host,))
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


class _AllRecords(logging.Handler):
    """Keeps every record of the test, all phases (caplog resets its handler per phase, so
    caplog.text read at teardown would be empty)."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture(autouse=True)
def no_key_in_logs(monkeypatch):
    """Every scenario runs with full debug logging; the key must never show up in any log
    record, in either case. Only its 4-character prefix may."""
    monkeypatch.setattr(weewx, "debug", 3)
    handler = _AllRecords()
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    assert_no_key(handler.records)


@pytest.fixture
def key():
    return KEY


@pytest.fixture
def record_us():
    return load_fixture("record_us.json")


@pytest.fixture
def record_metric():
    return load_fixture("record_metric_16.json")


@pytest.fixture
def record_metricwx():
    return load_fixture("record_metricwx_17.json")


@pytest.fixture
def archive(tmp_path):
    """Factory: archive(records=()) -> helpers.Archive backed by a real SQLite file."""
    count = [0]

    def make(records=()):
        count[0] += 1
        db = Archive(tmp_path / ("weewx-%d.sdb" % count[0]))
        if records:
            db.add(list(records))
        return db

    return make


@pytest.fixture
def fake_clock():
    return FakeClock()


@pytest.fixture
def fake_server(fake_clock):
    return FakeServer(clock=fake_clock)


@pytest.fixture
def make_client(fake_server):
    from user import smartmixin as sm

    def make(key=KEY, url=helpers.TEST_URL, timeout=15, server=None):
        post_url, state_url = sm.parse_server_url(url)
        client = sm.SmartMixinClient(key, post_url, state_url, timeout=timeout)
        client._open = FakeOpener(server or fake_server).open
        return client

    return make


@pytest.fixture
def thread_factory(fake_server, fake_clock, make_client):
    """Builds a SmartMixinThread wired to the fake server and the fake clock. Tests drive it
    one wake-up at a time with `thread.handle(items)`, as run_loop() would."""
    import queue

    from user import smartmixin as sm

    def make(
        db=None,
        exclude=frozenset(),
        skip_upload=False,
        log_success=True,
        log_failure=True,
        reader=None,
        startup=True,
        client=None,
        backfill_days=None,
    ):
        q = queue.Queue()
        # backfill_days=None: no history (EXT-1 behaviour); the service passes the setting.
        extra = {} if backfill_days is None else {"backfill_days": backfill_days}
        if reader is None and db is not None:
            reader = sm.ArchiveReader(db.manager_dict)
        thread = sm.SmartMixinThread(
            q,
            client=client or make_client(),
            manager_dict=db.manager_dict if db is not None else None,
            exclude=frozenset(exclude),
            log_success=log_success,
            log_failure=log_failure,
            skip_upload=skip_upload,
            reader=reader,
            now=fake_clock.now,
            sleep=fake_clock.sleep,
            monotonic=fake_clock.now,
            **extra,
        )
        if startup:
            thread.startup()
        return thread

    return make
