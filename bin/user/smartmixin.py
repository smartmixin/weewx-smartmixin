#
#    Copyright (c) 2026 SmartMixin
#
#    This program is free software: you can redistribute it and/or modify it under the terms
#    of the GNU General Public License as published by the Free Software Foundation, version 3.
#    See the file LICENSE for your full rights.
#
"""weewx-smartmixin: uploads WeeWX archive records to a SmartMixin push station.

Design in one paragraph: the WeeWX archive database is the durable queue and the server's
``/state`` endpoint is the cursor. Live archive records are posted as they arrive. When a post
fails, nothing is dropped: every record is already in the archive (StdArchive stores it before
any RESTful service sees it), so after a pause the thread asks ``/state`` where the server
stands and re-reads the missed records from the archive, oldest first, in batches. One cursor
("everything up to here has been handled") only ever moves forward.

History (backfill): at first start, when SmartMixin has nothing from the station, the archive of
the last `backfill_days` is sent oldest first before going live, like a catch-up. Archive records
older than what SmartMixin already has (an upgrade from 0.1, a larger `backfill_days`, a restored
archive) are sent newest first, below the server's `oldest`, so that `oldest` stays a contiguous
frontier and a restart continues where the last one stopped, without any local state.

Configuration, in weewx.conf::

    [StdRESTful]
        [[SmartMixin]]
            key = <the upload key shown in the SmartMixin app>
            # exclude_fields = lightning_distance
            # backfill_days = 365
            # backfill = false

The key never appears in a log message: only its first four characters do.
"""

import email.utils
import http.client
import json
import logging
import math
import queue
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from decimal import Decimal

import weeutil.logger
import weeutil.weeutil
import weewx
import weewx.manager
import weewx.restx
from weeutil.weeutil import timestamp_to_string, to_bool

log = logging.getLogger(__name__)

VERSION = "0.3.0"

DEFAULT_SERVER_URL = "https://ingest.smartmixin.io/api/push/v1/weewx"

# From the backend contract (ingest_contract.json, protocols.weewx.max_records_per_request).
MAX_RECORDS = 500
# Below the server's 2 MiB and nginx's default client_max_body_size of 1 MB.
MAX_BODY_BYTES = 1000000

# Always sent, never excluded, made integers when whole.
ENVELOPE = ("dateTime", "usUnits", "interval")

# Upload keys, as the backend defines them (apps/providers/push/constants.py and keys.py).
KEY_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
KEY_LENGTH = 24
KEY_PREFIX_LENGTH = 4

# Timings, in seconds.
# Between two requests of a catch-up or a history; the server may ask for more, up to
# POST_INTERVAL_MAX_S (/state min_post_interval_s), never for less.
CATCHUP_PAUSE_S = 2
POST_INTERVAL_MIN_S = CATCHUP_PAUSE_S
POST_INTERVAL_MAX_S = 600
BLOCKED_RETRY_S = 3600
BACKOFF_START_S = 60
BACKOFF_MAX_S = 1800
RETRY_AFTER_MAX_S = 6 * 3600
THROTTLED_DEFAULT_S = 60
DISABLED_DEFAULT_S = 3600
CERT_BACKOFF_MIN_S = 900
CLOCK_SKEW_WARN_S = 300
# The 400 codes of the ingest endpoint: the same records would be refused again, so the
# chunk is skipped. Any other 400 (a proxy, a CDN, a body we cannot read) is retried later.
REFUSED_CODES = frozenset(("invalid_payload", "future_timestamp"))
# The server accepts records up to 1 h ahead of its clock (future_timestamp beyond that); the
# catch-up reads that far ahead of the host clock, for station loggers that run fast.
MAX_FUTURE_SKEW_S = 3600
FAILING_ERROR_AFTER_S = 24 * 3600
ISSUES_LOG_EVERY_S = 3600
RESUME_MAX_DAYS = 7
# The server's upgrade notice (/state client.status "outdated") is logged at most this often.
NOTICE_EVERY_S = 24 * 3600
# A client that never fails reads /state this often anyway (notice, pacing, history cap), and
# tries again this soon when that read fails (it then stays live: POSTs say whether uploads
# work).
STATE_REFRESH_S = 24 * 3600
STATE_RETRY_S = 3600
# A 400 with SmartMixin's error envelope and a code this version does not know is retried
# like any transient error, but after this long on the same records they are sent in smaller
# requests and only the refused ones are skipped: a server-side mistake cannot stall the
# uploads forever.
UNKNOWN_400_SKIP_AFTER_S = 24 * 3600
# A bisection that has this many records refused and none accepted yet stops: the server
# refuses everything, and bisecting the rest would cost a request per record for nothing.
VALVE_MAX_UNPROVEN = 32

# History (backfill).
BACKFILL_DAYS_DEFAULT = 365
BACKFILL_DAYS_MIN = 1
BACKFILL_DAYS_MAX = 3650
# 2000-01-01 00:00:00 UTC: the server refuses older records.
HISTORY_MIN_TS = 946684800
# While older history is sent, new archive records are posted at least this often.
TOPUP_EVERY_S = 300
# A progress line every this many history batches (with log_success).
HISTORY_PROGRESS_EVERY = 20

TIMEOUT_DEFAULT_S = 15
TIMEOUT_MIN_S = 5
TIMEOUT_MAX_S = 120

RESPONSE_READ_LIMIT = 64 * 1024
MESSAGE_MAX_LENGTH = 200
USER_AGENT_MAX_LENGTH = 128
DEBUG_BODY_MAX_LENGTH = 2048

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

# Thread modes.
LIVE = "live"
SYNC = "sync"

# What to do with a server reply (see classify()).
OK = "ok"  # accepted: move the cursor
SKIP = "skip"  # refused for good: move the cursor, never send these again
BLOCK = "block"  # needs the user: probe /state hourly
PAUSE = "pause"  # the server asked us to wait (Retry-After)
SPLIT = "split"  # too large: post each half
BACKOFF = "backoff"  # transient: exponential backoff

# Every error code the server may send, and that this module knows how to handle.
KNOWN_CODES = (
    "unknown_key",
    "too_many_failures",
    "push_stations_disabled",
    "throttled",
    "insecure_transport",
    "protocol_mismatch",
    "passkey_mismatch",
    "invalid_payload",
    "future_timestamp",
    "too_many_records",
    "method_not_allowed",
    "client_unsupported",
)

_KEY_RE = re.compile("[%s]{%d}" % (KEY_ALPHABET, KEY_LENGTH))
_KEY_LOOKALIKES = str.maketrans({"i": "1", "l": "1", "o": "0"})
_FIELD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DIGITS_RE = re.compile(r"[0-9]+")

Action = namedtuple("Action", "kind wait")
ServerReply = namedtuple("ServerReply", "status code message body retry_after")


class ConfigError(ValueError):
    """weewx.conf holds something this extension cannot use."""


class TransportError(Exception):
    """The request did not get an HTTP reply (DNS, refused, reset, timeout, TLS...)."""

    def __init__(self, message, cert_problem=False):
        super().__init__(message)
        self.cert_problem = cert_problem


class _ValveStop(Exception):
    """Inside the unknown-400 bisection: a record outside the stuck range is refused too."""

    def __init__(self, reply):
        super().__init__(reply.code)
        self.reply = reply


class Pause(Exception):
    """Raised inside the posting thread: make no request for `wait` seconds."""

    def __init__(self, wait):
        super().__init__(wait)
        self.wait = wait


# ==============================================================================================
#    Pure helpers
# ==============================================================================================


def canonical_key(raw):
    """The key as the server stores it, or None if `raw` cannot be a key. Same rules as the
    backend: strip, lowercase, read i/l as 1 and o as 0, then 24 characters of the alphabet."""
    if not isinstance(raw, str) or not raw:
        return None
    key = raw.strip().lower().translate(_KEY_LOOKALIKES)
    return key if _KEY_RE.fullmatch(key) else None


def key_prefix(key):
    """The only form of the key that may appear in a log."""
    return key[:KEY_PREFIX_LENGTH]


def parse_server_url(url):
    """Returns (post_url, state_url). https only; http is allowed for loopback hosts."""
    if not isinstance(url, str) or not url.strip():
        raise ConfigError("server_url is empty")
    url = url.strip()
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 -- raises ValueError on a bad port
    except ValueError:
        raise ConfigError("server_url is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise ConfigError("server_url must start with https://")
    if not host:
        raise ConfigError("server_url has no host name")
    if "@" in parts.netloc:
        raise ConfigError("server_url must not contain a user name or password")
    if parts.query or parts.fragment or "?" in url or "#" in url:
        raise ConfigError("server_url must not contain a query (?) or a fragment (#)")
    if scheme == "http" and host.lower() not in LOOPBACK_HOSTS:
        raise ConfigError("server_url must use https:// (http:// only works for localhost)")
    post_url = urllib.parse.urlunsplit((scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    return post_url, post_url + "/state"


def parse_exclude_fields(option):
    """exclude_fields as a frozenset of exact, case-sensitive WeeWX field names."""
    if option is None:
        return frozenset()
    if isinstance(option, str):
        names = option.split(",")
    else:
        names = weeutil.weeutil.option_as_list(option)
    out = set()
    for raw in names:
        name = str(raw).strip()
        if not name:
            continue
        if not _FIELD_RE.fullmatch(name):
            log.warning(
                "SmartMixin: exclude_fields: ignoring %r, which is not a WeeWX field name",
                name[:64],
            )
            continue
        if name in ENVELOPE:
            log.error("SmartMixin: exclude_fields: %s is always sent and cannot be excluded", name)
            continue
        out.add(name)
    return frozenset(out)


def _is_whole(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and float(value).is_integer()
    )


def clean_record(record, exclude=frozenset(), columns=None):
    """The record as it is sent: archive columns only (when `columns` is known), without the
    excluded fields, None values and non-finite numbers. Values are otherwise sent raw: no unit
    conversion, no rounding. Returns None for a record without dateTime or usUnits."""
    allowed = None if columns is None else frozenset(columns)
    out = {}
    for name, value in record.items():
        if allowed is not None and name not in allowed:
            continue
        if value is None or name in exclude:
            continue
        if isinstance(value, Decimal):
            value = float(value)
        if isinstance(value, float) and not math.isfinite(value):
            log.debug("SmartMixin: dropped non-finite %s = %s", name, value)
            continue
        out[name] = value
    for name in ("dateTime", "usUnits"):
        if name not in out or not isinstance(out[name], (int, float)):
            log.error(
                "SmartMixin: skipped a record without %s (record time %s)",
                name,
                record.get("dateTime"),
            )
            return None
    out["dateTime"] = int(out["dateTime"])
    for name in ("usUnits", "interval"):
        if name in out and _is_whole(out[name]):
            out[name] = int(out[name])
    return out


def _json_default(value):
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def encode_record(record):
    return json.dumps(record, separators=(",", ":"), allow_nan=False, default=_json_default).encode(
        "utf-8"
    )


_BODY_PREFIX = b'{"records":['
_BODY_SUFFIX = b"]}"
_BODY_OVERHEAD = len(_BODY_PREFIX) + len(_BODY_SUFFIX)


def encode_chunks(records, max_records=MAX_RECORDS, max_bytes=MAX_BODY_BYTES):
    """Yields (body_bytes, records_in_chunk). Each record is encoded once; chunks hold at most
    `max_records` records and `max_bytes` bytes. A record that cannot fit alone is skipped."""
    parts, chunk, size = [], [], _BODY_OVERHEAD
    for record in records:
        try:
            data = encode_record(record)
        except (TypeError, ValueError) as e:
            log.error(
                "SmartMixin: record %s cannot be encoded (%s); skipped",
                _ts(record.get("dateTime")),
                e,
            )
            continue
        if _BODY_OVERHEAD + len(data) > max_bytes:
            log.error(
                "SmartMixin: record %s is too large to send (%d bytes); skipped",
                _ts(record.get("dateTime")),
                len(data),
            )
            continue
        extra = len(data) + (1 if parts else 0)
        if parts and (len(parts) >= max_records or size + extra > max_bytes):
            yield _BODY_PREFIX + b",".join(parts) + _BODY_SUFFIX, chunk
            parts, chunk, size = [], [], _BODY_OVERHEAD
            extra = len(data)
        parts.append(data)
        chunk.append(record)
        size += extra
    if parts:
        yield _BODY_PREFIX + b",".join(parts) + _BODY_SUFFIX, chunk


def parse_retry_after(value, default, now=None):
    """Retry-After as whole seconds or an HTTP-date, clamped to 1 .. RETRY_AFTER_MAX_S.
    `default` when missing or unreadable."""
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    if _DIGITS_RE.fullmatch(text):
        seconds = int(text)
    else:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return default
        if when is None:
            return default
        if when.tzinfo is None:
            import datetime

            when = when.replace(tzinfo=datetime.timezone.utc)
        seconds = int(math.ceil(when.timestamp() - (time.time() if now is None else now)))
    return max(1, min(RETRY_AFTER_MAX_S, seconds))


def classify(status, code, retry_after=None, now=None):
    """What to do with a reply. The error code wins over the status, so the kill switch pauses
    whether it comes as 503 or 403."""
    if code == "push_stations_disabled":
        return Action(PAUSE, parse_retry_after(retry_after, DISABLED_DEFAULT_S, now))
    if 200 <= status < 300:
        return Action(OK, 0)
    if status == 400 and code in REFUSED_CODES:
        return Action(SKIP, 0)
    if status in (401, 403, 404, 405, 410) or 300 <= status < 400:
        return Action(BLOCK, BLOCKED_RETRY_S)
    if status == 413:
        return Action(SPLIT, 0)
    if status == 429:
        return Action(PAUSE, parse_retry_after(retry_after, THROTTLED_DEFAULT_S, now))
    return Action(BACKOFF, parse_retry_after(retry_after, 0, now))


def user_agent():
    """weewx-smartmixin/0.2.0 weewx/5.4.0 python/3.11.2"""
    weewx_version = re.sub(r"[^0-9A-Za-z.+_-]", "", str(getattr(weewx, "__version__", "")))
    python_version = "%d.%d.%d" % tuple(sys.version_info[:3])
    ua = "weewx-smartmixin/%s weewx/%s python/%s" % (
        VERSION,
        weewx_version[:20] or "unknown",
        python_version,
    )
    return ua[:USER_AGENT_MAX_LENGTH]


def _sanitize(text, limit=MESSAGE_MAX_LENGTH):
    """Server text is not trusted in our logs: no control characters, bounded length."""
    cleaned = "".join(c if c.isprintable() else " " for c in str(text))
    return " ".join(cleaned.split())[:limit]


def _ts(ts):
    if ts is None:
        return "?"
    try:
        return timestamp_to_string(ts)
    except Exception:  # noqa: BLE001 -- only for a log line
        return str(ts)


def _duration(seconds):
    if seconds >= 120:
        return "%d minutes" % int(round(seconds / 60.0))
    return "%d seconds" % int(round(seconds))


def _plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def _estimate(records, limit, pause=CATCHUP_PAUSE_S):
    """Rough time to send `records`: one request per batch, `pause` apart, plus about a second
    of server time each."""
    requests = -(-records // max(1, limit))
    return _duration(requests * (pause + 1))


def server_post_interval(value):
    """/state min_post_interval_s: seconds between catch-up and history requests, clamped to
    POST_INTERVAL_MIN_S .. POST_INTERVAL_MAX_S. Missing or unreadable: CATCHUP_PAUSE_S."""
    if not _is_whole(value):
        return CATCHUP_PAUSE_S
    return max(POST_INTERVAL_MIN_S, min(POST_INTERVAL_MAX_S, int(value)))


def server_backfill_cap(value):
    """/state backfill_max_days: a whole number of days >= 1, or None (no cap) when missing,
    null or unreadable."""
    if _is_whole(value) and value >= 1:
        return int(value)
    return None


def _is_unknown_400(reply):
    """A 400 in SmartMixin's error envelope ({"detail": {"code": ...}}) with a code this
    version does not treat as a refusal. A 400 without a readable code (a proxy, an HTML page)
    is not one."""
    return (
        reply.status == 400
        and reply.code is not None
        and reply.code not in REFUSED_CODES
        and reply.code != "push_stations_disabled"
    )


def _count(mapping, name):
    value = mapping.get(name) if isinstance(mapping, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _debug_level():
    try:
        return int(weewx.debug or 0)
    except (TypeError, ValueError):
        return 0


# ==============================================================================================
#    HTTP client
# ==============================================================================================


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would copy the Authorization header to any host, and
    turn a POST into a body-less GET. A 3xx becomes an HTTPError instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _describe(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if not isinstance(reason, BaseException):
        return _sanitize(str(reason)), False
    text = str(reason) or type(reason).__name__
    cert = isinstance(reason, ssl.SSLCertVerificationError)
    return _sanitize("%s: %s" % (type(reason).__name__, text)), cert


class SmartMixinClient:
    """Talks to the endpoint. Holds the key in one private attribute; its repr shows only the
    key prefix."""

    def __init__(self, key, post_url, state_url, timeout=TIMEOUT_DEFAULT_S):
        canonical = canonical_key(key)
        if canonical is None:
            raise ConfigError(
                "the key must be the %d-character upload key shown in the "
                "SmartMixin app" % KEY_LENGTH
            )
        self.__key = canonical
        self.key_prefix = key_prefix(canonical)
        self.post_url = post_url
        self.state_url = state_url
        self.timeout = timeout
        self.user_agent = user_agent()
        self._open = self._build_opener().open

    def __repr__(self):
        return "SmartMixinClient(url=%r, key=%s...)" % (self.post_url, self.key_prefix)

    __str__ = __repr__

    @staticmethod
    def _build_opener():
        return urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            _NoRedirectHandler(),
        )

    def post(self, body):
        return self._request("POST", self.post_url, body)

    def get_state(self):
        return self._request("GET", self.state_url)

    def _request(self, method, url, body=None):
        req = urllib.request.Request(url, data=body, method=method)
        req.add_unredirected_header("Authorization", "Bearer " + self.__key)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", self.user_agent)
        if body is not None:
            req.add_header("Content-Type", "application/json; charset=utf-8")
            req.add_header("Content-Length", str(len(body)))
        try:
            response = self._open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            try:
                raw = e.read(RESPONSE_READ_LIMIT)
            except (OSError, http.client.HTTPException, ValueError):
                raw = b""
            finally:
                e.close()
            return self._reply(e.code, e.headers, raw)
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            message, cert = _describe(e)
            raise TransportError(message, cert_problem=cert) from None
        try:
            status = getattr(response, "status", None) or response.getcode()
            raw = response.read(RESPONSE_READ_LIMIT)
            headers = response.headers
        except (http.client.HTTPException, OSError) as e:
            message, cert = _describe(e)
            raise TransportError(message, cert_problem=cert) from None
        finally:
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass
        return self._reply(status, headers, raw)

    @staticmethod
    def _reply(status, headers, raw):
        body = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                body = parsed
        code = message = None
        if body is not None:
            detail = body.get("detail")
            if isinstance(detail, dict):
                code = detail.get("code")
                message = detail.get("message")
            elif isinstance(detail, str):
                message = detail
        if not (isinstance(code, str) and _CODE_RE.fullmatch(code)):
            code = None
        message = _sanitize(message) if isinstance(message, str) else None
        retry_after = headers.get("Retry-After") if headers is not None else None
        return ServerReply(int(status), code, message, body, retry_after)


# ==============================================================================================
#    Archive access
# ==============================================================================================


class ArchiveReader:
    """Reads the archive from the posting thread. Opens and closes a manager on every call:
    SQLite connections belong to the thread that opened them, weedb's MySQL driver does not
    reconnect, and a short connection never holds a lock StdArchive is waiting for."""

    def __init__(self, manager_dict):
        self.manager_dict = manager_dict

    def columns(self):
        with weewx.manager.open_manager(self.manager_dict) as dbmanager:
            return list(dbmanager.sqlkeys)

    def read_after(self, after_ts, until_ts, limit):
        """Up to `limit` records with after_ts < dateTime <= until_ts, oldest first. The rows
        are all fetched before returning, so no cursor stays open during network I/O."""
        with weewx.manager.open_manager(self.manager_dict) as dbmanager:
            sql = (
                "SELECT * FROM %s WHERE dateTime > ? AND dateTime <= ? "
                "ORDER BY dateTime ASC LIMIT ?" % dbmanager.table_name
            )
            rows = list(dbmanager.genSql(sql, (int(after_ts), int(until_ts), int(limit))))
            keys = list(dbmanager.sqlkeys)
        records = []
        last = None
        for row in rows:
            record = dict(zip(keys, row))
            # Same guard as Manager.genBatchRecords against repeated timestamps.
            if last is not None and record["dateTime"] <= last:
                continue
            last = record["dateTime"]
            records.append(record)
        return records

    def read_before(self, after_ts, before_ts, limit):
        """The `limit` newest records with after_ts < dateTime < before_ts, returned oldest
        first. Fetched before returning, like read_after."""
        with weewx.manager.open_manager(self.manager_dict) as dbmanager:
            sql = (
                "SELECT * FROM %s WHERE dateTime > ? AND dateTime < ? "
                "ORDER BY dateTime DESC LIMIT ?" % dbmanager.table_name
            )
            rows = list(dbmanager.genSql(sql, (int(after_ts), int(before_ts), int(limit))))
            keys = list(dbmanager.sqlkeys)
        rows.reverse()
        records = []
        last = None
        for row in rows:
            record = dict(zip(keys, row))
            if last is not None and record["dateTime"] <= last:
                continue
            last = record["dateTime"]
            records.append(record)
        return records

    def count(self, after_ts, before_ts):
        """Number of records with after_ts < dateTime < before_ts."""
        with weewx.manager.open_manager(self.manager_dict) as dbmanager:
            sql = "SELECT COUNT(*) FROM %s WHERE dateTime > ? AND dateTime < ?" % (
                dbmanager.table_name
            )
            rows = list(dbmanager.genSql(sql, (int(after_ts), int(before_ts))))
        return int(rows[0][0] or 0) if rows else 0


# ==============================================================================================
#    Posting thread
# ==============================================================================================


class SmartMixinThread(weewx.restx.RESTThread):
    """Posts live records and catches up from the archive after any failure. Never drops a
    record it cannot get back, never dies on an error."""

    def __init__(
        self,
        q,
        client,
        manager_dict=None,
        exclude=frozenset(),
        log_success=True,
        log_failure=True,
        timeout=TIMEOUT_DEFAULT_S,
        skip_upload=False,
        reader=None,
        now=None,
        sleep=None,
        backfill_days=None,
        monotonic=None,
    ):
        """backfill_days: how far back history goes (days), or None for no history at all
        (backfill = false)."""
        super().__init__(
            q,
            protocol_name="SmartMixin",
            manager_dict=manager_dict,
            log_success=log_success,
            log_failure=log_failure,
            timeout=timeout,
            skip_upload=skip_upload,
        )
        self.client = client
        self.backfill_days = backfill_days
        self.exclude = frozenset(exclude)
        if reader is None and manager_dict is not None:
            reader = ArchiveReader(manager_dict)
        self.reader = reader
        self.stop_event = threading.Event()
        self._now = now or time.time
        # Durations that must not jump with the wall clock (NTP setting the clock of a
        # computer without RTC at boot).
        self._mono = monotonic or time.monotonic
        self._sleep = sleep or self.stop_event.wait
        self._random = random.Random()

        self.mode = SYNC
        self.cursor = None
        # Before the first sync: just before the oldest record left in the archive while
        # waiting (paused, or queued behind the sync). Used only if SmartMixin has nothing
        # from this station yet, so those records are caught up instead of skipped.
        self.unsent_after = None
        self.not_before = 0.0
        self.backoff_s = None
        self.failing_since = None
        self.failures = 0
        self.limit = MAX_RECORDS
        self.columns = None
        self._columns_warned = False
        self._split_warned = False
        self._issues_logged = {}
        self._stats = {"records": 0, "stored": 0, "duplicates": 0}
        self._hstats = {"records": 0, "stored": 0, "duplicates": 0}
        # Everything at or after this time is handled by the history (sent, or refused for
        # good). Only moves down, like the cursor only moves up: a batch the server refused is
        # below the server's `oldest` but is not sent again by this process.
        self.history_hi = None
        self._history_top = None
        self._history_logged = False
        # A first start (case A) whose catch-up has not completed yet: it stays case A while
        # SmartMixin has nothing from the station, even if a request failed in between.
        self._case_a_pending = False
        self._oldest_missing_logged = False
        self._last_post_at = None
        # Server-tunable (from /state): seconds between catch-up and history requests, and a
        # cap on backfill_days. Absent: CATCHUP_PAUSE_S and no cap, as in 0.2.0.
        self.post_interval = CATCHUP_PAUSE_S
        self.backfill_cap = None
        self._cap_logged = None
        self._notice_at = None
        self._non_json_at = None
        # When /state was last read (_mono): a client that never fails still reads it once a
        # day, so the notice and the pacing reach it.
        self._state_at = None
        # Unknown-400 safety valve, per direction (False: forward, True: history): the records
        # stuck behind an unknown 400, as (first, last, since) with `since` from _mono.
        self._stuck = {False: None, True: None}
        self._valve_state = None
        # Unknown 400 codes already shown to refuse single records (a bisection skipped some
        # and the server accepted others): code -> when last seen (_mono). While seen within a
        # day, a new refusal with that code is bisected at once instead of after a day.
        self._proven = {}

    # -- lifecycle ---------------------------------------------------------------------------

    def run(self):
        # Unlike RESTThread.run(), no manager is held for the thread's lifetime.
        self.run_loop()

    def run_loop(self, dbmanager=None):
        try:
            self.startup()
        except Exception as e:  # noqa: BLE001 -- the thread must not die
            log.error("SmartMixin: unexpected error at startup (%s: %s)", type(e).__name__, e)
            weeutil.logger.log_traceback(log.error, "    ****  ")
        while not self.stop_event.is_set():
            items, stop = self._collect(self._wait_time())
            if stop or self.stop_event.is_set():
                return
            self.handle(items)

    def startup(self):
        """Read the archive columns; resume from /state at the first wake-up."""
        self.mode = LIVE if self.skip_upload else SYNC
        if self.skip_upload and self.backfill_days is not None:
            log.info("SmartMixin: skip_upload is on: the history (backfill) is not simulated")
        self._load_columns()
        if self.columns is not None and self.exclude:
            unknown = sorted(self.exclude - self.columns)
            if unknown:
                log.warning(
                    "SmartMixin: exclude_fields lists names that are not in your archive: %s",
                    ", ".join(unknown),
                )

    def _wait_time(self):
        now = self._now()
        if self.mode == LIVE and now >= self.not_before:
            return None
        return max(0.0, self.not_before - now)

    def _collect(self, timeout):
        """Wait for a record (or until `timeout`), then drain a burst. Returns (items, stop)."""
        items = []
        try:
            item = self.queue.get() if timeout is None else self.queue.get(timeout=timeout)
        except queue.Empty:
            return items, False
        if item is None:
            return items, True
        items.append(item)
        while len(items) < MAX_RECORDS:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                return items, True
            items.append(item)
        return items, False

    # -- one wake-up -------------------------------------------------------------------------

    def handle(self, items):
        """One wake-up of the loop, with the records taken from the queue."""
        if (
            self.mode == LIVE
            and self._state_at is not None
            and self._mono() - self._state_at >= STATE_REFRESH_S
        ):
            self._refresh_state()
        if self._now() < self.not_before:
            if items:
                self._left_in_archive(items)
                log.debug(
                    "SmartMixin: paused; %s left in the archive for later",
                    _plural(len(items), "record"),
                )
            return
        try:
            if self.mode == SYNC:
                self._left_in_archive(items)
                self.sync()
            else:
                self.post_live(items)
        except Pause as p:
            self._enter_pause(p.wait)
        except Exception as e:  # noqa: BLE001 -- the thread must not die
            log.error(
                "SmartMixin: unexpected error (%s: %s); will retry",
                type(e).__name__,
                _sanitize(e, 300),
            )
            weeutil.logger.log_traceback(log.error, "    ****  ")
            self._enter_pause(self._backoff(log_it=False).wait)

    def _left_in_archive(self, items):
        """Queued records the catch-up must cover. Only matters before any cursor exists."""
        if self.cursor is not None:
            return
        stamps = [int(i["dateTime"]) for i in items if _is_whole(i.get("dateTime"))]
        if stamps:
            first = min(stamps) - 1
            if self.unsent_after is None or first < self.unsent_after:
                self.unsent_after = first

    def _enter_pause(self, wait):
        self.not_before = self._now() + wait
        self.mode = SYNC

    def post_live(self, items):
        records = []
        seen = set()
        for item in items:
            record = clean_record(item, self.exclude, self.columns)
            if record is None:
                continue
            ts = record["dateTime"]
            if (self.cursor is not None and ts <= self.cursor) or ts in seen:
                continue
            seen.add(ts)
            records.append(record)
        if not records:
            return
        records.sort(key=lambda r: r["dateTime"])
        try:
            for body, chunk in encode_chunks(records, self.limit, MAX_BODY_BYTES):
                self._post_chunk(body, chunk, live=True)
        except Exception:
            # Bound the catch-up to the outage when nothing was ever accepted.
            if self.cursor is None:
                self.cursor = records[0]["dateTime"] - 1
            raise

    def sync(self):
        """Resume from /state: post what the server is missing from the archive, oldest first
        (case A, a first start with backfill, is the same catch-up from the backfill floor),
        then the history below the server's oldest record, newest first (case B), then go
        live."""
        if self.skip_upload:
            self.mode = LIVE
            return
        state = self._read_state()
        now = self._now()
        newest, oldest = state["newest"], state["oldest"]
        backfill = self.backfill_days is not None
        if backfill:
            # History goes back `days`: backfill_days, or less if the server caps it. The cap
            # is for history only (case A, case B): the catch-up after an outage still covers
            # backfill_days, or the records of the outage would never be sent. A first start
            # still under way in this process is history, so the cap stops it too.
            days = self._history_days()
            window = days if self._case_a_pending else self.backfill_days
        else:
            days = window = RESUME_MAX_DAYS
        floor = max(int(now) - window * 86400, HISTORY_MIN_TS)
        history_floor = max(int(now) - days * 86400, HISTORY_MIN_TS)

        known = [t for t in (self.cursor, newest) if t is not None]
        case_a = backfill and newest is None and (not known or self._case_a_pending)
        if case_a:
            self._case_a_pending = True
            # Everything above the floor goes through the forward catch-up: a batch refused
            # there is below the server's oldest later, and must not come back as history.
            self._history_done(history_floor + 1)
            known.append(history_floor)
        elif not known and self.unsent_after is not None:
            known = [self.unsent_after]
        self.unsent_after = None
        if not known:
            self._go_live()
            self._log_no_record_yet()
            return
        start = max(known)
        if start < floor:
            log.info(
                "SmartMixin: the last record SmartMixin has is from %s, more than %d days "
                "ago; resuming from %s (%s)",
                _ts(start),
                window,
                _ts(floor),
                (
                    "backfill_days = %d" % window
                    if window == self.backfill_days
                    else "SmartMixin limits the history to %d days for now" % days
                )
                if backfill
                else "backfill = false: older records are not sent",
            )
            start = floor
        self._advance(start)
        if self.reader is None:
            self._go_live()
            return
        if case_a:
            until = int(now) + MAX_FUTURE_SKEW_S
            total = self.reader.count(start, until + 1)
            if total:
                self._log_history_start(start, until, "oldest first", total)
            else:
                self._log_no_record_yet()
        if not self._forward():
            return
        self._case_a_pending = False
        # Case B, unless everything above the floor is known to be handled already.
        if backfill and (self.history_hi is None or self.history_hi > history_floor + 1):
            if not state["has_oldest"]:
                if not self._oldest_missing_logged:
                    log.info(
                        "SmartMixin: the server does not report its oldest record; history "
                        "before %s is not sent",
                        _ts(newest if newest is not None else self.cursor),
                    )
                    self._oldest_missing_logged = True
            elif oldest is not None and not self._history(history_floor, oldest):
                return
        self._go_live()

    def _log_no_record_yet(self):
        if self.log_success:
            log.info(
                "SmartMixin: SmartMixin has no record from this station yet; "
                "sending new records from now on"
            )

    def _log_history_start(self, floor, hi, order, total):
        log.info(
            "SmartMixin: sending history from %s to %s (%s, up to %s, about %s)",
            _ts(floor),
            _ts(hi),
            order,
            _plural(total, "record"),
            _estimate(total, self.limit, self.post_interval),
        )

    def _history_days(self):
        """backfill_days, or the server's cap when lower (logged once per cap value)."""
        cap = self.backfill_cap
        if cap is None or cap >= self.backfill_days:
            self._cap_logged = None
            return self.backfill_days
        if self._cap_logged != cap:
            log.info(
                "SmartMixin: SmartMixin limits the history to %d days for now "
                "(backfill_days = %d): older history is not sent while it does",
                cap,
                self.backfill_days,
            )
            self._cap_logged = cap
        return cap

    def _read_state(self):
        """GET /state. Returns {"newest", "oldest": int or None, "has_oldest": bool}; raises
        Pause when it cannot be used. Also applies the server's clock and records limit, and
        re-reads the archive columns. An older server sends no `oldest` (has_oldest False)."""
        try:
            reply = self.client.get_state()
        except TransportError as e:
            raise self._transport_pause(e) from None
        action = classify(reply.status, reply.code, reply.retry_after, self._now())
        if action.kind != OK:
            if action.kind in (SKIP, SPLIT):
                action = Action(BACKOFF, 0)
            raise self._pause_for(action, reply)
        state = reply.body if isinstance(reply.body, dict) else None
        newest = state.get("newest") if state is not None else None
        if state is None or not (newest is None or _is_whole(newest)):
            raise self._backoff("unreadable reply to the state request (HTTP %d)" % reply.status)
        # A 200 here does not end a failure streak: only a POST 2xx (_on_success) or a sync
        # with nothing left to post (_go_live) does, or a failing POST would never back off.
        self._check_clock(state.get("server_time"), self._now())
        limit = state.get("max_records_per_request")
        self.limit = (
            min(MAX_RECORDS, int(limit)) if _is_whole(limit) and limit >= 1 else MAX_RECORDS
        )
        self._apply_hooks(state)
        self._load_columns()
        oldest = state.get("oldest")
        has_oldest = "oldest" in state and (oldest is None or _is_whole(oldest))
        return {
            "newest": None if newest is None else int(newest),
            "oldest": int(oldest) if has_oldest and oldest is not None else None,
            "has_oldest": has_oldest,
        }

    def _apply_hooks(self, state):
        """The 0.3.0 hooks of a /state body, all optional: absent or unreadable means 0.2.0
        behaviour."""
        self._state_at = self._mono()
        self.post_interval = server_post_interval(state.get("min_post_interval_s"))
        self.backfill_cap = server_backfill_cap(state.get("backfill_max_days"))
        self._upgrade_notice(state.get("client"))

    def _refresh_state(self):
        """Once a day while live: read /state for the 0.3.0 hooks only. The thread stays live
        whatever the answer; a failed read is tried again in an hour, quietly (the POSTs report
        any real problem)."""
        self._state_at = self._mono() - STATE_REFRESH_S + STATE_RETRY_S
        try:
            reply = self.client.get_state()
        except TransportError as e:
            log.debug("SmartMixin: daily state request failed (%s)", e)
            return
        if not 200 <= reply.status < 300 or not isinstance(reply.body, dict):
            log.debug("SmartMixin: daily state request failed (HTTP %d)", reply.status)
            return
        self._apply_hooks(reply.body)

    def _upgrade_notice(self, client):
        """/state client: {"latest", "status", "message"}. Only status "outdated" is acted on:
        one warning a day. Anything else, or anything unreadable, is ignored."""
        if not isinstance(client, dict) or client.get("status") != "outdated":
            return
        now = self._mono()
        if self._notice_at is not None and now - self._notice_at < NOTICE_EVERY_S:
            return
        self._notice_at = now
        message = client.get("message")
        text = _sanitize(message).rstrip(" .") if isinstance(message, str) else ""
        if not text:
            latest = client.get("latest")
            latest = _sanitize(latest, 32) if isinstance(latest, str) else ""
            text = "a newer version of the extension is available%s" % (
                " (%s)" % latest if latest else ""
            )
        log.warning(
            "SmartMixin: update available: %s. This is version %s; to update, install the "
            "new zip with weectl extension install (your settings are kept).",
            text,
            VERSION,
        )

    def _forward(self):
        """Posts every archive record after the cursor, oldest first, in batches. Returns False
        when the thread was asked to stop."""
        self._stats = {"records": 0, "stored": 0, "duplicates": 0}
        first = last = None
        while True:
            if self.stop_event.is_set():
                return False
            n, batch_first, batch_last = self._forward_batch()
            if batch_first is not None:
                first = batch_first if first is None else first
                last = batch_last
            if n < self.limit:
                break
            if self._sleep(self.post_interval):
                return False
        if self._stats["records"] and self.log_success:
            log.info(
                "SmartMixin: caught up %s from %s to %s (stored %d, duplicates %d)",
                _plural(self._stats["records"], "record"),
                _ts(first),
                _ts(last),
                self._stats["stored"],
                self._stats["duplicates"],
            )
        return True

    def _forward_batch(self, live=False):
        """One batch after the cursor. Returns (rows read, first posted, last posted)."""
        until = int(self._now()) + MAX_FUTURE_SKEW_S
        rows = self.reader.read_after(self.cursor, until, self.limit)
        if not rows:
            return 0, None, None
        records = [
            r for r in (clean_record(row, self.exclude, None) for row in rows) if r is not None
        ]
        first = last = None
        for body, chunk in encode_chunks(records, self.limit, MAX_BODY_BYTES):
            self._post_chunk(body, chunk, live=live)
            first = chunk[0]["dateTime"] if first is None else first
            last = chunk[-1]["dateTime"]
        self._advance(rows[-1]["dateTime"])
        return len(rows), first, last

    def _history(self, floor, oldest):
        """Case B: archive records with floor < dateTime < the server's oldest, newest first,
        one batch at a time, each request ascending inside. The newest chunk of a batch goes
        first, so a pause in the middle of a batch never leaves a hole under the server's
        oldest. Live records are topped up every TOPUP_EVERY_S. Returns False when the thread
        was asked to stop."""
        hi = oldest if self.history_hi is None else min(oldest, self.history_hi)
        if hi - floor <= 1:
            return True
        total = self.reader.count(floor, hi)
        if not total:
            return True
        if not self._history_logged:  # once per process, not again after each pause
            self._log_history_start(floor, hi, "newest first", total)
            self._history_logged = True
        batches = 0
        last_topup = self._now()
        while True:
            if self.stop_event.is_set():
                return False
            rows = self.reader.read_before(floor, hi, self.limit)
            if not rows:
                break
            records = [
                r for r in (clean_record(row, self.exclude, None) for row in rows) if r is not None
            ]
            chunks = list(encode_chunks(records, self.limit, MAX_BODY_BYTES))
            for body, chunk in reversed(chunks):
                self._post_chunk(body, chunk, live=False, history=True)
                if self._history_top is None:
                    self._history_top = chunk[-1]["dateTime"]
            hi = rows[0]["dateTime"]
            self._history_done(hi)
            batches += 1
            if self.log_success and batches % HISTORY_PROGRESS_EVERY == 0:
                log.info(
                    "SmartMixin: history: %s sent so far, down to %s",
                    _plural(self._hstats["records"], "record"),
                    _ts(hi),
                )
            if len(rows) < self.limit:
                break
            if self._now() - last_topup >= TOPUP_EVERY_S:
                self._forward_batch(live=True)
                last_topup = self._now()
            if self._sleep(self.post_interval):
                return False
        if self._hstats["records"] and self.log_success:
            log.info(
                "SmartMixin: history sent: %s from %s to %s (stored %d, duplicates %d)",
                _plural(self._hstats["records"], "record"),
                _ts(hi),
                _ts(self._history_top),
                self._hstats["stored"],
                self._hstats["duplicates"],
            )
        return True

    # -- posting -----------------------------------------------------------------------------

    def _post_chunk(self, body, chunk, live, history=False, valve=False):
        """Posts one request. valve: inside the unknown-400 bisection of stuck records."""
        first, last = chunk[0]["dateTime"], chunk[-1]["dateTime"]
        if _debug_level() >= 2:
            log.debug(
                "SmartMixin: posting %s (%d bytes) from %s to %s",
                _plural(len(chunk), "record"),
                len(body),
                _ts(first),
                _ts(last),
            )
        if _debug_level() >= 3:
            log.debug(
                "SmartMixin: body: %s", body[:DEBUG_BODY_MAX_LENGTH].decode("utf-8", "replace")
            )
        if self.skip_upload:
            log.info(
                "SmartMixin: skip_upload is on: would post %s (%d bytes)",
                _plural(len(chunk), "record"),
                len(body),
            )
            self._handled(chunk, history)
            return
        self._pace(live)
        try:
            reply = self.client.post(body)
        except TransportError as e:
            raise self._transport_pause(e) from None
        finally:
            self._last_post_at = self._now()
        action = classify(reply.status, reply.code, reply.retry_after, self._now())
        if action.kind == OK:
            if valve:
                self._valve_state["accepted"] = True
            else:
                self._stuck[history] = None
            self._on_success(reply, chunk, live, history)
            self._handled(chunk, history)
            return
        if action.kind == SKIP:
            self._on_refused(reply, chunk)
            self._handled(chunk, history)
            return
        if action.kind == SPLIT:
            self._split(reply, chunk, live, history, valve)
            return
        if action.kind == BACKOFF and _is_unknown_400(reply):
            if valve:
                self._valve_refused(reply, chunk, live, history)
                return
            if self._proven_code(reply.code):
                self._stuck[history] = (first, last, self._mono())
                self._valve(reply, chunk, live, history, proven=True)
                return
            if self._stuck_for_long(chunk, history):
                self._valve(reply, chunk, live, history)
                return
        raise self._pause_for(action, reply)

    def _proven_code(self, code):
        seen = self._proven.get(code)
        now = self._mono()
        if seen is None or now - seen >= UNKNOWN_400_SKIP_AFTER_S:
            self._proven.pop(code, None)
            return False
        self._proven[code] = now
        return True

    def _stuck_for_long(self, chunk, history):
        """An unknown 400 for `chunk`: True when the records at its head (the oldest for the
        forward catch-up, the newest for the history) have been refused this way for
        UNKNOWN_400_SKIP_AFTER_S. Starts the clock otherwise."""
        first, last = chunk[0]["dateTime"], chunk[-1]["dateTime"]
        head = last if history else first
        now = self._mono()
        stuck = self._stuck[history]
        if stuck is None or not stuck[0] <= head <= stuck[1]:
            self._stuck[history] = (first, last, now)
            return False
        return now - stuck[2] >= UNKNOWN_400_SKIP_AFTER_S

    def _valve(self, reply, chunk, live, history, proven=False):
        """The server has refused the records at the head of `chunk` with an unknown 400 for a
        day. Send the chunk in halves down to single records. A refused record is skipped only
        if it is one of the records refused for a day (the stuck range) and the server accepted
        at least one other record of this bisection: a server that refuses everything is a
        server-side problem, and the records stay in the archive for when it is fixed."""
        lo, hi, _since = self._stuck[history]
        log.warning(
            "SmartMixin: the server %s the records from %s to %s with an error this version "
            "does not know (HTTP 400 %s%s); sending them in smaller requests to skip only the "
            "refused ones. Updating the extension may help.",
            "refuses again"
            if proven
            else "has refused for more than %s" % _plural(UNKNOWN_400_SKIP_AFTER_S // 3600, "hour"),
            _ts(lo),
            _ts(hi),
            reply.code,
            ": %s" % reply.message if reply.message else "",
        )
        self._valve_state = {
            "lo": lo,
            "hi": hi,
            "pending": [],
            "accepted": False,
            "skipped": 0,
        }
        try:
            try:
                if len(chunk) == 1:
                    self._valve_refused(reply, chunk, live, history)
                else:
                    self._post_halves(chunk, live, history, valve=True)
                stopped = None
            except _ValveStop as e:
                stopped = e.reply
            state = self._valve_state
            if state["pending"] and state["accepted"]:
                self._skip_pending(history)
            if state["skipped"] and state["accepted"]:
                self._proven[reply.code] = self._mono()
            if stopped is None and not state["pending"]:
                self._stuck[history] = None
                return
        finally:
            self._valve_state = None
        if stopped is None:
            stopped = reply
        if not state["accepted"] and len(chunk) == 1:
            # One record, refused alone: nothing to compare with. Wait for the next record.
            self._stuck[history] = (lo, hi, self._mono())
            log.debug("SmartMixin: record %s is still refused (HTTP 400 %s)", _ts(lo), stopped.code)
        elif not state["accepted"]:
            # Nothing accepted: start the day again rather than bisecting every retry, and the
            # code is no longer known to refuse single records only.
            self._stuck[history] = (lo, hi, self._mono())
            self._proven.pop(reply.code, None)
            log.error(
                "SmartMixin: the server accepted none of the records it was sent while "
                "isolating the refused ones (HTTP 400 %s); the records still refused are not "
                "skipped: they stay in your archive and are sent when SmartMixin accepts "
                "them. Updating the extension may help.",
                stopped.code,
            )
        else:
            self._stuck[history] = None
        raise self._pause_for(Action(BACKOFF, 0), stopped)

    def _valve_refused(self, reply, chunk, live, history):
        """Inside the bisection: an unknown 400 for `chunk`."""
        if len(chunk) > 1:
            self._post_halves(chunk, live, history, valve=True)
            return
        state = self._valve_state
        ts = chunk[0]["dateTime"]
        if not state["lo"] <= ts <= state["hi"]:
            # Not refused for a day yet: it gets its own day, from its own first refusal.
            raise _ValveStop(reply)
        state["pending"].append((ts, reply))
        if not state["accepted"] and len(state["pending"]) >= VALVE_MAX_UNPROVEN:
            raise _ValveStop(reply)

    def _skip_pending(self, history):
        """The refused records of the stuck range, now known to be refused alone: skipped."""
        state = self._valve_state
        pending, state["pending"] = state["pending"], []
        state["skipped"] += len(pending)
        for ts, reply in pending:
            log.error(
                "SmartMixin: the server has refused record %s for more than %s (HTTP 400 "
                "%s%s); skipped, it will not be sent again.",
                _ts(ts),
                _plural(UNKNOWN_400_SKIP_AFTER_S // 3600, "hour"),
                reply.code,
                ": %s" % reply.message if reply.message else "",
            )
            if history:
                self._history_done(ts)
            else:
                self._advance(ts)

    def _split(self, reply, chunk, live, history=False, valve=False):
        if len(chunk) == 1:
            log.error(
                "SmartMixin: record %s is too large for the server (HTTP 413); skipped",
                _ts(chunk[0]["dateTime"]),
            )
            self._handled(chunk, history)
            return
        if not self._split_warned:
            log.warning(
                "SmartMixin: the server found a request too large (HTTP 413%s); "
                "sending smaller requests",
                " " + reply.code if reply.code else "",
            )
            self._split_warned = True
        self._post_halves(chunk, live, history, valve)

    def _post_halves(self, chunk, live, history, valve):
        middle = len(chunk) // 2
        halves = (chunk[:middle], chunk[middle:])
        if history:  # newer half first, so the server's oldest never skips a hole
            halves = halves[::-1]
        for half in halves:
            subs = list(encode_chunks(half, self.limit, MAX_BODY_BYTES))
            for body, sub in reversed(subs) if history else subs:
                self._post_chunk(body, sub, live, history, valve)

    def _pace(self, live=False):
        """At least CATCHUP_PAUSE_S between two POSTs, whatever posts them (batches, the chunks
        of one batch, 413 halves, top-ups): at most 30 a minute against the server's 60. Before
        a catch-up or history request, the server's min_post_interval_s when it asks for more;
        live records are not held back by it."""
        if self.stop_event.is_set():
            raise Pause(0)  # a slow server never lets the wait below run
        if self._last_post_at is None:
            return
        gap = CATCHUP_PAUSE_S if live else self.post_interval
        # Bounded by the gap itself: the wall clock may have been set back since.
        wait = min(gap, self._last_post_at + gap - self._now())
        if wait > 0 and self._sleep(wait):
            raise Pause(0)  # stopping: run_loop exits before any other request

    def _handled(self, chunk, history):
        """The chunk is done with (accepted, or refused for good)."""
        if self._valve_state is not None and self._valve_state["pending"]:
            # The cursor moves past refused records of the bisection: they are skipped.
            self._skip_pending(history)
        if history:
            self._history_done(chunk[0]["dateTime"])
        else:
            self._advance(chunk[-1]["dateTime"])

    def _advance(self, ts):
        if self.cursor is None or ts > self.cursor:
            self.cursor = ts

    def _history_done(self, ts):
        if self.history_hi is None or ts < self.history_hi:
            self.history_hi = ts

    def _go_live(self):
        """The catch-up is done: nothing is left to post, so a failure streak is over."""
        self._on_reply_ok()
        self.mode = LIVE

    def _on_reply_ok(self):
        if self.failing_since is not None and self.log_failure:
            log.info(
                "SmartMixin: the server answers again after %s",
                _plural(self.failures, "failed attempt"),
            )
        self.backoff_s = None
        self.failing_since = None
        self.failures = 0

    def _on_success(self, reply, chunk, live, history=False):
        self._on_reply_ok()
        counts = reply.body
        if counts is None:
            now = self._mono()
            if self._non_json_at is None or now - self._non_json_at >= ISSUES_LOG_EVERY_S:
                log.warning(
                    "SmartMixin: the server accepted %s but its reply was not JSON",
                    _plural(len(chunk), "record"),
                )
                self._non_json_at = now
            counts = {}
        stored, duplicates = _count(counts, "stored"), _count(counts, "duplicates")
        stats = self._hstats if history else self._stats
        stats["records"] += len(chunk)
        stats["stored"] += stored
        stats["duplicates"] += duplicates
        if live and self.log_success:
            log.info(
                "SmartMixin: published %s up to %s (stored %d, duplicates %d)",
                _plural(len(chunk), "record"),
                _ts(chunk[-1]["dateTime"]),
                stored,
                duplicates,
            )
        self._log_issues(counts)

    def _log_issues(self, counts):
        """Refused records and per-field issues, at most once an hour per distinct set."""
        refused = [
            (k, _count(counts, k))
            for k in ("refused_future", "refused_invalid")
            if _count(counts, k)
        ]
        issues = counts.get("issues") if isinstance(counts.get("issues"), list) else []
        parts = ["%s %d" % (k.replace("_", " "), n) for k, n in refused]
        signature = [k for k, _n in refused]
        for issue in issues[:20]:
            if not isinstance(issue, dict):
                continue
            field = _sanitize(issue.get("field"), 64)
            reason = _sanitize(issue.get("reason"), 64)
            parts.append("%s: %s (%d)" % (field, reason, _count(issue, "count")))
            signature.append((field, reason))
        if not parts:
            return
        signature = tuple(sorted(signature, key=str))
        now = self._now()
        last = self._issues_logged.get(signature)
        if last is not None and now - last < ISSUES_LOG_EVERY_S:
            return
        self._issues_logged[signature] = now
        log.info("SmartMixin: the server did not keep everything: %s", "; ".join(parts))

    def _on_refused(self, reply, chunk):
        what = reply.code or "HTTP %d" % reply.status
        detail = (": %s" % reply.message) if reply.message else ""
        hint = ""
        if reply.code == "future_timestamp":
            hint = " Check the station clock: is NTP running?"
        log.error(
            "SmartMixin: the server refused %s from %s to %s (%s)%s; they will not be "
            "sent again.%s",
            _plural(len(chunk), "record"),
            _ts(chunk[0]["dateTime"]),
            _ts(chunk[-1]["dateTime"]),
            what,
            detail,
            hint,
        )
        if isinstance(reply.body, dict):
            self._log_issues(reply.body)

    # -- pauses ------------------------------------------------------------------------------

    def _pause_for(self, action, reply):
        if action.kind == BLOCK:
            log.error("%s Next check in %s.", self._block_message(reply), _duration(action.wait))
            return Pause(action.wait)
        if action.kind == PAUSE:
            if reply.code == "push_stations_disabled":
                log.warning(
                    "SmartMixin: uploads paused by SmartMixin; will resume automatically "
                    "(next check in %s)",
                    _duration(action.wait),
                )
            else:
                log.warning(
                    "SmartMixin: the server asked to slow down (%s); next try in %s",
                    reply.code or "HTTP %d" % reply.status,
                    _duration(action.wait),
                )
            return Pause(action.wait)
        what = "HTTP %d%s" % (reply.status, " " + reply.code if reply.code else "")
        return self._backoff(what, retry_after=action.wait)

    def _block_message(self, reply):
        status, code = reply.status, reply.code
        detail = (": %s" % reply.message) if reply.message else ""
        if code == "client_unsupported":
            return (
                "SmartMixin: SmartMixin no longer accepts version %s of this extension "
                "(client_unsupported)%s. Update the extension: install the latest "
                "weewx-smartmixin zip with weectl extension install, then restart WeeWX."
                % (VERSION, detail)
            )
        if status == 401:
            return (
                "SmartMixin: SmartMixin rejected the key (prefix %s): copy it again from the "
                "SmartMixin app, then restart WeeWX." % self.client.key_prefix
            )
        if code == "protocol_mismatch":
            return (
                "SmartMixin: this station already receives data through another protocol "
                "(e.g. WeeWX's WU uploader); use a new SmartMixin station for this "
                "extension (protocol_mismatch)."
            )
        if code == "insecure_transport":
            return (
                "SmartMixin: the server refused a non-HTTPS upload (insecure_transport): "
                "server_url must start with https://."
            )
        if 300 <= status < 400:
            return (
                "SmartMixin: the server answered with a redirect (HTTP %d), redirect "
                "refused: check server_url." % status
            )
        if status in (404, 405, 410):
            return "SmartMixin: the server answered HTTP %d for %s: check server_url." % (
                status,
                self.client.post_url,
            )
        return "SmartMixin: the server refused the upload (HTTP %d%s)%s." % (
            status,
            " " + code if code else "",
            detail,
        )

    def _transport_pause(self, error):
        if error.cert_problem:
            return self._backoff(str(error), minimum=CERT_BACKOFF_MIN_S, cert_problem=True)
        return self._backoff(str(error))

    def _backoff(self, what="", retry_after=0, minimum=0, cert_problem=False, log_it=True):
        """Exponential backoff from 60 s to 30 min, +/- 10 %; Retry-After when longer."""
        now = self._now()
        first = self.failing_since is None
        if first:
            self.failing_since = now
        self.failures += 1
        self.backoff_s = (
            BACKOFF_START_S if self.backoff_s is None else min(BACKOFF_MAX_S, self.backoff_s * 2)
        )
        wait = max(self.backoff_s * self._random.uniform(0.9, 1.1), retry_after, minimum)
        if not log_it:
            pass
        elif cert_problem:
            log.error(
                "SmartMixin: the server's TLS certificate could not be verified (%s): "
                "check this computer's clock and its CA certificates (ca-certificates "
                "package); next try in %s",
                what,
                _duration(wait),
            )
        elif now - self.failing_since >= FAILING_ERROR_AFTER_S:
            log.error(
                "SmartMixin: uploads have been failing for %s (%s); next try in %s. "
                "Records stay in the archive and are sent when the server answers.",
                _duration(now - self.failing_since),
                what,
                _duration(wait),
            )
        elif self.log_failure:
            level = logging.WARNING if first else logging.INFO
            log.log(level, "SmartMixin: upload failed (%s); next try in %s", what, _duration(wait))
        return Pause(wait)

    # -- misc --------------------------------------------------------------------------------

    def _check_clock(self, server_time, now):
        if not _is_whole(server_time):
            return
        skew = now - server_time
        if abs(skew) > CLOCK_SKEW_WARN_S:
            log.warning(
                "SmartMixin: this computer's clock is %d seconds %s SmartMixin's: check "
                "the station clock (is NTP running?). Records more than 1 hour in the "
                "future are refused.",
                abs(skew),
                "ahead of" if skew > 0 else "behind",
            )

    def _load_columns(self):
        if self.reader is None:
            return
        try:
            self.columns = frozenset(self.reader.columns())
        except Exception as e:  # noqa: BLE001
            if not self._columns_warned:
                log.warning(
                    "SmartMixin: cannot read the archive column names (%s); live records "
                    "are sent with every field they carry",
                    _sanitize(e),
                )
                self._columns_warned = True


# ==============================================================================================
#    Configuration and the WeeWX service
# ==============================================================================================


class Settings:
    """The validated [[SmartMixin]] options. Its repr hides the key."""

    __slots__ = (
        "key",
        "post_url",
        "state_url",
        "timeout",
        "log_success",
        "log_failure",
        "exclude",
        "data_binding",
        "skip_upload",
        "backfill",
        "backfill_days",
    )

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values[name])

    def __repr__(self):
        shown = ["key=%s..." % key_prefix(self.key)]
        shown += ["%s=%r" % (n, getattr(self, n)) for n in self.__slots__ if n != "key"]
        return "Settings(%s)" % ", ".join(shown)

    __str__ = __repr__


def _option_bool(site_dict, name, default):
    try:
        return to_bool(site_dict.get(name, default))
    except (ValueError, TypeError):
        raise ConfigError("%s must be true or false" % name) from None


def parse_settings(site_dict, config_dict):
    """Validated settings, or None when no key is set. Raises ConfigError."""
    raw = site_dict.get("key")
    if raw is None or (isinstance(raw, str) and raw.strip() in ("", "replace_me")):
        return None
    if not isinstance(raw, str):
        raise ConfigError(
            "the key must be the %d-character upload key shown in the SmartMixin "
            "app (got a list of values: remove the commas)" % KEY_LENGTH
        )
    key = canonical_key(raw)
    if key is None:
        raise ConfigError(
            "the key must be the %d-character upload key shown in the SmartMixin "
            "app (got %d characters)" % (KEY_LENGTH, len(raw.strip()))
        )
    post_url, state_url = parse_server_url(site_dict.get("server_url", DEFAULT_SERVER_URL))

    timeout = str(site_dict.get("timeout", TIMEOUT_DEFAULT_S)).strip()
    if not _DIGITS_RE.fullmatch(timeout) or not TIMEOUT_MIN_S <= int(timeout) <= TIMEOUT_MAX_S:
        raise ConfigError(
            "timeout must be a whole number of seconds from %d to %d"
            % (TIMEOUT_MIN_S, TIMEOUT_MAX_S)
        )

    backfill_days = str(site_dict.get("backfill_days", BACKFILL_DAYS_DEFAULT)).strip()
    if (
        not _DIGITS_RE.fullmatch(backfill_days)
        or not BACKFILL_DAYS_MIN <= int(backfill_days) <= BACKFILL_DAYS_MAX
    ):
        raise ConfigError(
            "backfill_days must be a whole number of days from %d to %d"
            % (BACKFILL_DAYS_MIN, BACKFILL_DAYS_MAX)
        )

    data_binding = site_dict.get("data_binding") or config_dict.get("StdArchive", {}).get(
        "data_binding", "wx_binding"
    )
    if data_binding not in config_dict.get("DataBindings", {}):
        raise ConfigError("data_binding %s is not defined in [DataBindings]" % data_binding)

    return Settings(
        key=key,
        post_url=post_url,
        state_url=state_url,
        timeout=int(timeout),
        log_success=_option_bool(site_dict, "log_success", True),
        log_failure=_option_bool(site_dict, "log_failure", True),
        exclude=parse_exclude_fields(site_dict.get("exclude_fields")),
        data_binding=data_binding,
        skip_upload=_option_bool(site_dict, "skip_upload", False),
        backfill=_option_bool(site_dict, "backfill", True),
        backfill_days=int(backfill_days),
    )


class SmartMixin(weewx.restx.StdRESTful):
    """Uploads archive records to a SmartMixin push station.

    Add to weewx.conf, [Engine][[Services]] restful_services: user.smartmixin.SmartMixin
    """

    def __init__(self, engine, config_dict):
        super().__init__(engine, config_dict)
        site_dict = weewx.restx.get_site_dict(config_dict, "SmartMixin")
        if site_dict is None:
            return
        try:
            settings = parse_settings(site_dict, config_dict)
        except ConfigError as e:
            log.error("SmartMixin: %s. Uploads are disabled until weewx.conf is fixed.", e)
            return
        if settings is None:
            log.info(
                "SmartMixin: no key set in [StdRESTful] [[SmartMixin]]; uploads are "
                "disabled. Paste the upload key from the SmartMixin app, then restart "
                "WeeWX."
            )
            return
        try:
            manager_dict = weewx.manager.get_manager_dict_from_config(
                config_dict, settings.data_binding
            )
        except Exception as e:  # noqa: BLE001
            log.error(
                "SmartMixin: cannot use data binding %s (%s); uploads are disabled",
                settings.data_binding,
                _sanitize(e),
            )
            return
        client = SmartMixinClient(
            settings.key, settings.post_url, settings.state_url, timeout=settings.timeout
        )
        self.archive_queue = queue.Queue()
        self.archive_thread = SmartMixinThread(
            self.archive_queue,
            client=client,
            manager_dict=manager_dict,
            exclude=settings.exclude,
            log_success=settings.log_success,
            log_failure=settings.log_failure,
            timeout=settings.timeout,
            skip_upload=settings.skip_upload,
            backfill_days=settings.backfill_days if settings.backfill else None,
        )
        self.archive_thread.start()
        self.bind(weewx.NEW_ARCHIVE_RECORD, self.new_archive_record)
        log.info(
            "SmartMixin: version %s; uploading archive records to %s with key %s...; "
            "excluded fields: %s; history: %s%s",
            VERSION,
            settings.post_url,
            client.key_prefix,
            ", ".join(sorted(settings.exclude)) or "none",
            "up to %d days" % settings.backfill_days if settings.backfill else "off",
            " (skip_upload: nothing is sent)" if settings.skip_upload else "",
        )

    def new_archive_record(self, event):
        # A copy: later services share the dict.
        self.archive_queue.put(dict(event.record))

    def shutDown(self):
        thread = getattr(self, "archive_thread", None)
        if thread is not None:
            thread.stop_event.set()
        super().shutDown()
