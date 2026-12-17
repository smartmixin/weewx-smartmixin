"""Test doubles shared by the test modules: fake clock, fake SmartMixin server, fake engine,
archive helpers and configuration builders. Nothing here talks to a real network."""

import collections
import email.message
import io
import json
import logging
import os
import urllib.error
from io import StringIO

import configobj
import weewx
import weewx.manager

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(TESTS_DIR)
FIXTURES_DIR = os.path.join(TESTS_DIR, "fixtures")

# A valid upload key: 24 characters from the backend alphabet (no i, l, o, u).
KEY = "abcd2345efgh6789jkmn0pqr"
KEY_PREFIX = "abcd"
KEY_PREFIX_LENGTH = 4

TEST_URL = "https://ingest.example.test/api/push/v1/weewx"
TEST_STATE_URL = TEST_URL + "/state"

# 2025-12-16 10:15:00 UTC, the fixture record time.
T0 = 1765880100

# What FakeServer sends in /state `client` by default.
LATEST = "0.3.0"

WEEWX_VERSION = tuple(int(x) for x in weewx.__version__.split(".")[:2])


def assert_no_key(records):
    """The key, in any case, must not be in any log message or logged traceback."""
    formatter = logging.Formatter()
    texts = []
    for record in records:
        texts.append(record.getMessage())
        if record.exc_info:
            texts.append(formatter.formatException(record.exc_info))
    blob = "\n".join(texts)
    for form in (KEY, KEY.upper(), KEY[KEY_PREFIX_LENGTH:]):
        assert form not in blob, "the key leaked into the logs"


def load_fixture(name):
    with open(os.path.join(FIXTURES_DIR, name)) as f:
        return json.load(f)


def wview_extended_schema():
    """The wview_extended schema, wherever this WeeWX version keeps it."""
    try:
        import weewx.schemas.wview_extended as mod  # WeeWX >= 5.2
    except ImportError:
        import schemas.wview_extended as mod  # WeeWX 4.x and 5.0/5.1
    return mod.schema


def make_series(start, n, step=300, template=None):
    """n archive records, `step` seconds apart, starting at `start`."""
    template = dict(template or load_fixture("record_us.json"))
    out = []
    for i in range(n):
        rec = dict(template)
        rec["dateTime"] = start + i * step
        rec["outTemp"] = 40.0 + (i % 20)
        out.append(rec)
    return out


class Archive:
    """A real SQLite WeeWX archive in a temporary directory."""

    def __init__(self, path):
        self.path = str(path)
        self.database_dict = {"database_name": self.path, "driver": "weedb.sqlite"}
        self.manager_dict = {
            "manager": "weewx.manager.Manager",
            "table_name": "archive",
            "schema": None,
            "database_dict": dict(self.database_dict),
        }
        with weewx.manager.Manager.open_with_create(
            dict(self.database_dict), schema=wview_extended_schema()
        ):
            pass

    def add(self, records):
        if isinstance(records, dict):
            records = [records]
        with weewx.manager.Manager.open(dict(self.database_dict)) as db:
            db.addRecord([dict(r) for r in records])

    def all(self):
        with weewx.manager.Manager.open(dict(self.database_dict)) as db:
            return [
                dict(zip(db.sqlkeys, row))
                for row in db.genSql("SELECT * FROM archive ORDER BY dateTime ASC")
            ]

    def columns(self):
        with weewx.manager.Manager.open(dict(self.database_dict)) as db:
            return list(db.sqlkeys)


class FakeClock:
    """Injectable now() and sleep(); sleeping advances time instantly."""

    def __init__(self, start=T0 + 3600):
        self.t = float(start)
        self.sleeps = []
        self.on_sleep = None

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds

    def sleep(self, seconds):
        """Returns True when the thread should stop (never, here)."""
        self.sleeps.append(seconds)
        self.t += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds)
        return False


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = _headers(headers)
        self.read_sizes = []

    def getcode(self):
        return self.status

    def read(self, amt=None):
        self.read_sizes.append(amt)
        if amt is None:
            return self._body
        return self._body[:amt]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _headers(headers):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return msg


def _encode_body(body):
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body).encode("utf-8")


# `at`: the fake clock's time when the request was made.
Request = collections.namedtuple("Request", "method url headers unredirected data timeout at")

NGINX_413 = (
    b"<html>\r\n<head><title>413 Request Entity Too Large</title></head>\r\n<body>\r\n"
    b"<center><h1>413 Request Entity Too Large</h1></center>\r\n"
    b"<hr><center>nginx</center>\r\n</body>\r\n</html>\r\n"
)


class FakeServer:
    """Stands in for `opener.open`. Simulates the SmartMixin WeeWX endpoint:

    - GET  .../state  -> {"newest", "oldest", "protocol", "server_time",
                          "max_records_per_request", "client", "min_post_interval_s",
                          "backfill_max_days"}; `oldest` is the smallest stored dateTime
                          (or the `oldest` attribute when nothing is stored), and is left out
                          with omit_oldest=True, as an older backend would. The last three
                          (0.3.0 hooks) are left out with omit_compat=True, as a backend from
                          before them would
    - POST ...        -> stores records by dateTime, counts duplicates, moves `newest` forward

    Scripted replies (status, body, headers) or exceptions are consumed first, per method.
    """

    def __init__(self, clock=None, newest=None, max_records=500, omit_oldest=False):
        self.clock = clock or FakeClock()
        self.newest = newest
        self.oldest = None
        self.omit_oldest = omit_oldest
        # 0.3.0 hooks, as the backend sends them when it has nothing special to say.
        self.client = {"latest": LATEST, "status": "ok", "message": None}
        self.min_post_interval_s = 2
        self.backfill_max_days = None
        self.omit_compat = False
        self.max_records = max_records
        self.server_time_offset = 0
        self.requests = []
        self.stored = {}
        self.post_counts = collections.Counter()
        self.script = {"GET": collections.deque(), "POST": collections.deque()}
        self.before_reply = None

    # -- scripting -------------------------------------------------------------------------
    def reply(self, method, status, body=None, headers=None, times=1):
        for _ in range(times):
            self.script[method].append(("reply", status, body, headers))

    def fail(self, method, exc, times=1):
        for _ in range(times):
            self.script[method].append(("raise", exc, None, None))

    def seed(self, records):
        """The server already holds these records (from an earlier run)."""
        for rec in records:
            self.stored[rec["dateTime"]] = dict(rec)
        if self.stored:
            top = max(self.stored)
            if self.newest is None or top > self.newest:
                self.newest = top

    def current_oldest(self):
        known = [
            t for t in (min(self.stored) if self.stored else None, self.oldest) if t is not None
        ]
        return min(known) if known else None

    def state_body(self):
        """The body of a GET /state reply."""
        state = {
            "newest": self.newest,
            "oldest": self.current_oldest(),
            "protocol": "weewx",
            "server_time": int(self.clock.now()) + self.server_time_offset,
            "max_records_per_request": self.max_records,
            "client": self.client,
            "min_post_interval_s": self.min_post_interval_s,
            "backfill_max_days": self.backfill_max_days,
        }
        if self.omit_oldest:
            del state["oldest"]
        if self.omit_compat:
            for name in ("client", "min_post_interval_s", "backfill_max_days"):
                del state[name]
        return state

    # -- inspection ------------------------------------------------------------------------
    @property
    def posts(self):
        """Records of every POST, as parsed lists (in request order)."""
        return [
            json.loads(r.data.decode("utf-8"))["records"]
            for r in self.requests
            if r.method == "POST"
        ]

    @property
    def gets(self):
        return [r for r in self.requests if r.method == "GET"]

    def posted_datetimes(self):
        return [rec["dateTime"] for batch in self.posts for rec in batch]

    # -- the opener ------------------------------------------------------------------------
    def __call__(self, req, timeout=None):
        method = req.get_method()
        self.requests.append(
            Request(
                method,
                req.full_url,
                dict(req.headers),
                dict(req.unredirected_hdrs),
                req.data,
                timeout,
                self.clock.now(),
            )
        )
        if self.before_reply is not None:
            self.before_reply(req)
        if self.script[method]:
            kind, a, body, headers = self.script[method].popleft()
            if kind == "raise":
                raise a
            return self._respond(req, a, body, headers)
        if method == "GET":
            return self._respond(req, 200, self.state_body())
        records = json.loads(req.data.decode("utf-8"))["records"]
        if not records:
            return self._respond(req, 400, error_body("invalid_payload", "no records"))
        stored = duplicates = 0
        for rec in records:
            self.post_counts[rec["dateTime"]] += 1
            if rec["dateTime"] in self.stored:
                duplicates += 1
            else:
                stored += 1
                self.stored[rec["dateTime"]] = rec
        newest = max(r["dateTime"] for r in records)
        if self.newest is None or newest > self.newest:
            self.newest = newest
        return self._respond(
            req,
            200,
            {
                "stored": stored,
                "duplicates": duplicates,
                "throttled": 0,
                "refused_future": 0,
                "refused_invalid": 0,
                "newest": self.newest,
                "issues": [],
            },
        )

    def _respond(self, req, status, body, headers=None):
        raw = _encode_body(body)
        if 200 <= status < 300:
            return FakeResponse(status, raw, headers)
        raise urllib.error.HTTPError(
            req.full_url, status, "status %d" % status, _headers(headers), io.BytesIO(raw)
        )


def error_body(code, message="error"):
    return {"detail": {"code": code, "message": message}}


class FakeOpener:
    def __init__(self, server):
        self.server = server

    def open(self, req, timeout=None):
        return self.server(req, timeout=timeout)


class FakeEngine:
    def __init__(self):
        self.bindings = []
        self.stn_info = None

    def bind(self, event_type, callback):
        self.bindings.append((event_type, callback))


BASE_CONFIG = """
WEEWX_ROOT = {root}

[StdArchive]
    data_binding = wx_binding

[DataBindings]
    [[wx_binding]]
        database = archive_sqlite
        table_name = archive
        manager = weewx.manager.Manager
        schema = {schema}
    [[other_binding]]
        database = archive_sqlite
        table_name = archive
        manager = weewx.manager.Manager
        schema = {schema}

[Databases]
    [[archive_sqlite]]
        database_name = {db_name}
        database_type = SQLite

[DatabaseTypes]
    [[SQLite]]
        driver = weedb.sqlite
        SQLITE_ROOT = {sqlite_root}

[StdRESTful]
{restful}
"""


def schema_name():
    if WEEWX_VERSION >= (5, 2):
        return "weewx.schemas.wview_extended.schema"
    return "schemas.wview_extended.schema"


def make_config(section=None, root="/nonexistent", db_path=None, root_options="", restful_extra=""):
    """A configobj like weewx.conf. `section` is the body of [[SmartMixin]], as a dict
    of options, or None to leave the section out."""
    if db_path is None:
        db_path = os.path.join(root, "archive", "weewx.sdb")
    lines = []
    if restful_extra:
        lines.append(restful_extra)
    if section is not None:
        lines.append("    [[SmartMixin]]")
        for k, v in section.items():
            lines.append("        %s = %s" % (k, v))
    text = BASE_CONFIG.format(
        root=root,
        schema=schema_name(),
        db_name=os.path.basename(db_path),
        sqlite_root=os.path.dirname(db_path),
        restful="\n".join(lines),
    )
    if root_options:
        text = root_options + "\n" + text
    return configobj.ConfigObj(StringIO(text), encoding="utf-8")
