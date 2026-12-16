"""The JSON body: raw archive values, no conversion (plan §5), and chunking (§4.4)."""

import json
import logging
from decimal import Decimal

import pytest
import weewx.restx

from helpers import T0, make_series
from user import smartmixin as sm

FIXTURES = ["record_us", "record_metric", "record_metricwx"]


def strict_loads(body):
    def refuse(value):
        raise ValueError("non-standard JSON constant %s" % value)

    return json.loads(body.decode("utf-8"), parse_constant=refuse)


@pytest.mark.parametrize("fixture", FIXTURES)
def test_archive_values_sent_unchanged(fixture, request, archive):
    record = request.getfixturevalue(fixture)
    db = archive([record])
    reader = sm.ArchiveReader(db.manager_dict)
    rows = reader.read_after(record["dateTime"] - 1, record["dateTime"], 10)
    assert len(rows) == 1
    cleaned = sm.clean_record(rows[0], frozenset(), reader.columns())
    assert cleaned == record
    assert cleaned["usUnits"] == record["usUnits"]
    chunks = list(sm.encode_chunks([cleaned]))
    assert len(chunks) == 1
    body, recs = chunks[0]
    assert strict_loads(body) == {"records": [record]}
    assert recs == [cleaned]


@pytest.mark.parametrize("fixture", FIXTURES)
def test_unit_system_passed_through(fixture, request):
    record = request.getfixturevalue(fixture)
    assert sm.clean_record(record, frozenset(), None)["usUnits"] == record["usUnits"]


def test_none_values_left_out(record_us):
    record_us.update(inTemp=None, soilTemp1=None)
    cleaned = sm.clean_record(record_us, frozenset(), None)
    assert "inTemp" not in cleaned and "soilTemp1" not in cleaned


def test_archive_row_none_columns_left_out(archive, record_us):
    db = archive([record_us])
    row = sm.ArchiveReader(db.manager_dict).read_after(T0 - 1, T0, 1)[0]
    assert row["inTemp"] is None  # the archive has ~100 empty columns
    assert set(sm.clean_record(row, frozenset(), None)) == set(record_us)


def test_excluded_fields_left_out(record_us):
    cleaned = sm.clean_record(record_us, frozenset({"lightning_distance"}), None)
    assert "lightning_distance" not in cleaned
    assert cleaned["lightning_strike_count"] == 2.0
    assert len(cleaned) == len(record_us) - 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_values_dropped(record_us, bad):
    record_us["outTemp"] = bad
    record_us["windSpeed"] = bad
    cleaned = sm.clean_record(record_us, frozenset(), None)
    assert "outTemp" not in cleaned and "windSpeed" not in cleaned
    body, _ = next(sm.encode_chunks([cleaned]))
    assert b"NaN" not in body and b"Infinity" not in body
    strict_loads(body)


def test_non_finite_decimal_dropped(record_us):
    record_us["outTemp"] = Decimal("NaN")
    cleaned = sm.clean_record(record_us, frozenset(), None)
    assert "outTemp" not in cleaned


def test_envelope_made_integers(record_us):
    record_us.update(dateTime=float(T0), usUnits=1.0, interval=5.0)
    cleaned = sm.clean_record(record_us, frozenset(), None)
    for name, value in (("dateTime", T0), ("usUnits", 1), ("interval", 5)):
        assert cleaned[name] == value
        assert type(cleaned[name]) is int
    body, _ = next(sm.encode_chunks([cleaned]))
    assert b'"interval":5,' in body or b'"interval":5}' in body


def test_fractional_interval_kept(record_us):
    record_us["interval"] = 0.5
    assert sm.clean_record(record_us, frozenset(), None)["interval"] == 0.5


def test_decimal_becomes_float(record_us):
    record_us["outTemp"] = Decimal("10.5")
    cleaned = sm.clean_record(record_us, frozenset(), None)
    body, _ = next(sm.encode_chunks([cleaned]))
    assert strict_loads(body)["records"][0]["outTemp"] == 10.5


def test_other_values_not_rounded_or_retyped(record_us):
    record_us["outTemp"] = 50.123456789
    record_us["lightning_strike_count"] = 3.0
    cleaned = sm.clean_record(record_us, frozenset(), None)
    rec = strict_loads(next(sm.encode_chunks([cleaned]))[0])["records"][0]
    assert rec["outTemp"] == 50.123456789
    assert rec["lightning_strike_count"] == 3.0
    assert isinstance(rec["lightning_strike_count"], float)


def test_live_record_filtered_to_archive_columns(record_us, archive):
    db = archive()
    live = dict(record_us, dayRain=0.3, hourRain=0.1, rain24=0.5, interval=5.0)
    cleaned = sm.clean_record(live, frozenset(), db.columns())
    for name in ("dayRain", "hourRain", "rain24"):
        assert name not in cleaned
    assert cleaned == record_us


def test_live_record_kept_whole_without_columns(record_us):
    live = dict(record_us, dayRain=0.3, hourRain=0.1, rain24=0.5)
    cleaned = sm.clean_record(live, frozenset(), None)
    assert cleaned["dayRain"] == 0.3 and cleaned["rain24"] == 0.5


def test_unknown_columns_logged_once_at_thread_start(
    thread_factory, record_us, fake_server, caplog
):
    class BrokenReader:
        def columns(self):
            raise RuntimeError("database is locked")

        def read_after(self, *args):
            return []

    fake_server.newest = None
    thread = thread_factory(reader=BrokenReader())
    warnings = [
        r for r in caplog.records if r.levelno == logging.WARNING and "column" in r.getMessage()
    ]
    assert len(warnings) == 1
    thread.handle([])  # startup: /state says nothing was ever sent -> live
    thread.handle([dict(record_us, dayRain=0.3)])
    assert fake_server.posts[-1][0]["dayRain"] == 0.3


@pytest.mark.parametrize("missing", ["dateTime", "usUnits"])
def test_record_without_envelope_skipped(record_us, missing, caplog):
    del record_us[missing]
    assert sm.clean_record(record_us, frozenset(), None) is None
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_get_record_never_called(thread_factory, archive, fake_server, fake_clock, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("WeeWX's posting helpers must not be used")

    for name in ("get_record", "process_record", "post_with_retries", "post_request"):
        monkeypatch.setattr(weewx.restx.RESTThread, name, forbidden, raising=False)
    series = make_series(T0, 6)
    db = archive(series[:3])
    fake_server.newest = T0
    fake_clock.t = T0 + 3600
    thread = thread_factory(db=db)
    thread.handle([])  # resume
    db.add(series[3:])
    thread.handle(series[3:])  # live
    assert sorted(fake_server.stored) == [r["dateTime"] for r in series[1:]]


# -- encode_chunks ---------------------------------------------------------------------------


def test_body_shape():
    recs = [{"dateTime": T0, "usUnits": 1, "interval": 5, "outTemp": 50.0}]
    body, chunk = next(sm.encode_chunks(recs))
    assert body == b'{"records":[{"dateTime":1765880100,"usUnits":1,"interval":5,"outTemp":50.0}]}'
    assert chunk == recs


def test_501_records_give_500_plus_1():
    recs = [sm.clean_record(r, frozenset(), None) for r in make_series(T0, 501)]
    chunks = list(sm.encode_chunks(recs, sm.MAX_RECORDS, sm.MAX_BODY_BYTES))
    assert [len(c) for _, c in chunks] == [500, 1]
    assert [len(strict_loads(b)["records"]) for b, _ in chunks] == [500, 1]
    assert [r["dateTime"] for _, c in chunks for r in c] == [r["dateTime"] for r in recs]


def test_byte_cap_splits():
    recs = [sm.clean_record(r, frozenset(), None) for r in make_series(T0, 10)]
    one, _ = next(sm.encode_chunks(recs[:1]))
    cap = len(one) * 3
    chunks = list(sm.encode_chunks(recs, 500, cap))
    assert len(chunks) > 1
    for body, chunk in chunks:
        assert len(body) <= cap
        assert strict_loads(body)["records"] == chunk
    assert [r["dateTime"] for _, c in chunks for r in c] == [r["dateTime"] for r in recs]


def test_oversized_single_record_skipped(caplog):
    small = {"dateTime": T0, "usUnits": 1, "interval": 5, "outTemp": 1.0}
    huge = {"dateTime": T0 + 300, "usUnits": 1, "interval": 5, "note": "x" * 5000}
    after = {"dateTime": T0 + 600, "usUnits": 1, "interval": 5, "outTemp": 2.0}
    chunks = list(sm.encode_chunks([small, huge, after], 500, 1000))
    sent = [r["dateTime"] for _, c in chunks for r in c]
    assert sent == [T0, T0 + 600]
    assert any(r.levelno == logging.ERROR and "too large" in r.getMessage() for r in caplog.records)


def test_default_caps():
    assert sm.MAX_RECORDS == 500
    assert sm.MAX_BODY_BYTES == 1000000
    assert sm.ENVELOPE == ("dateTime", "usUnits", "interval")
