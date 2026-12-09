"""Concurrent month fetch: ordered, bounded, all-or-nothing (no network)."""
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openaq_explorer import aggregate, s3archive

IST = timezone(timedelta(hours=5, minutes=30))
PST = timezone(timedelta(hours=-8))


def row(day):
    return {"datetime": f"2024-02-{day:02d}T00:00:00+00:00", "value": float(day)}


def hourly_utc(y, m, d, tz):
    """A full UTC day of hourly readings, stamped in the station's own offset."""
    return [{"datetime": datetime(y, m, d, h, 30, tzinfo=timezone.utc)
             .astimezone(tz).isoformat(),
             "value": 10.0, "parameter": "pm25", "units": "µg/m³"} for h in range(24)]


def hourly_local(y, m, d, tz):
    """A full local day, the way a local-day-grouped archive file holds it."""
    return [{"datetime": datetime(y, m, d, h, 45, tzinfo=tz).isoformat(),
             "value": 10.0, "parameter": "pm25", "units": "µg/m³"} for h in range(24)]


def test_rows_come_back_in_day_order_with_summed_rejections(monkeypatch):
    seen = []

    def fake(lid, y, m, d):
        seen.append((y, m, d))
        time.sleep(0.02 if d % 2 else 0)   # later days can finish first
        return [row(d)], d % 3
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    rows, rejected = s3archive.fetch_month_counted(1, 2024, 2)
    assert [r["value"] for r in rows] == [float(d) for d in range(1, 30)]
    assert seen == [(2024, 2, d) for d in range(1, 30)]   # no boundary reads
    assert rejected == sum(d % 3 for d in range(1, 30))


def test_local_day_files_are_complete_without_reading_a_boundary_file(monkeypatch):
    # Karve Road Pune's files are whole local days; nothing extra is needed.
    seen = []

    def fake(lid, y, m, d):
        seen.append((y, m, d))
        return hourly_local(y, m, d, IST), 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    rows, _ = s3archive.fetch_month_counted(1, 2025, 3)
    assert seen == [(2025, 3, d) for d in range(1, 32)]
    stats = {s.date: s for s in aggregate.daily_stats(rows)}
    assert stats["2025-03-01"].coverage == 1.0 and stats["2025-03-31"].coverage == 1.0


def test_utc_day_files_get_the_boundary_files_for_complete_edge_days(monkeypatch):
    seen = []

    def fake(lid, y, m, d):
        seen.append((y, m, d))
        return hourly_utc(y, m, d, IST), 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    rows, _ = s3archive.fetch_month_counted(1, 2025, 3)
    assert (2025, 2, 28) in seen and (2025, 4, 1) in seen
    # rows stay in calendar order, boundary file first
    assert rows[0]["datetime"][:10] == "2025-02-28"
    stats = {s.date: s for s in aggregate.daily_stats(rows)}
    # local Mar 1 00:00-05:00 lives in the Feb 28 file
    assert stats["2025-03-01"].n_samples == 24 and stats["2025-03-01"].coverage == 1.0
    assert stats["2025-03-31"].coverage == 1.0


def test_negative_offset_last_local_day_is_completed_by_the_next_file(monkeypatch):
    monkeypatch.setattr(s3archive, "fetch_day_counted",
                        lambda l, y, m, d: (hourly_utc(y, m, d, PST), 0))
    rows, _ = s3archive.fetch_month_counted(1, 2025, 3)
    stats = {s.date: s for s in aggregate.daily_stats(rows)}
    # local Mar 31 16:00-23:59 lives in the Apr 1 file
    assert stats["2025-03-31"].n_samples == 24 and stats["2025-03-31"].coverage == 1.0
    assert stats["2025-03-01"].coverage == 1.0


def test_missing_boundary_file_leaves_the_edge_day_partial_not_missing(monkeypatch):
    def fake(l, y, m, d):
        if (y, m) != (2025, 3):      # the boundary files are not in the archive
            return [], 0
        return hourly_utc(y, m, d, IST), 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    rows, _ = s3archive.fetch_month_counted(1, 2025, 3)
    stats = {s.date: s for s in aggregate.daily_stats(rows)}
    # the first local day is real but thin: 18 of its 24 hours, shown as such
    assert stats["2025-03-01"].n_samples == 18
    assert stats["2025-03-01"].coverage == 0.75
    assert stats["2025-03-31"].coverage == 1.0


def test_year_edges_skip_the_neighbour_that_does_not_exist(monkeypatch):
    seen = []

    def fake(lid, y, m, d):
        seen.append((y, m, d))
        # a local date outside the month: the station's files are UTC days
        stamp = "0001-02-01" if y == 1 else "9999-11-01"
        return [{"datetime": f"{stamp}T00:00:00+00:00", "value": 1.0}], 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    s3archive.fetch_month_counted(1, 1, 1)          # no year-0 December 31
    assert (1, 1, 2) in seen and not any(y < 1 for (y, _, _) in seen)
    seen.clear()
    s3archive.fetch_month_counted(1, 9999, 12)      # no year-10000 January 1
    assert (9999, 11, 30) in seen and not any(y > 9999 for (y, _, _) in seen)


def test_concurrency_is_bounded_and_real(monkeypatch):
    lock, state = threading.Lock(), {"now": 0, "peak": 0, "calls": 0}
    def fake(lid, y, m, d):
        with lock:
            state["now"] += 1; state["calls"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.03)
        with lock:
            state["now"] -= 1
        return [], 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    s3archive.fetch_month_counted(1, 2025, 1, workers=4)
    assert state["calls"] == 31          # January: one request per day file
    assert 2 <= state["peak"] <= 4


def test_one_failure_raises_and_returns_no_partial_month(monkeypatch):
    def fake(lid, y, m, d):
        if d == 3:
            raise ConnectionError("boom")
        return [row(d)], 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    with pytest.raises(ConnectionError):
        s3archive.fetch_month_counted(1, 2024, 2)


def test_failure_stops_unstarted_days(monkeypatch):
    calls = []
    def fake(lid, y, m, d):
        calls.append(d)
        if d == 1:
            raise OSError("down")
        time.sleep(0.05)
        return [], 0
    monkeypatch.setattr(s3archive, "fetch_day_counted", fake)
    with pytest.raises(OSError):
        s3archive.fetch_month_counted(1, 2025, 1, workers=2)
    assert len(calls) < 31


def test_single_worker_matches_serial_result(monkeypatch):
    monkeypatch.setattr(s3archive, "fetch_day_counted", lambda l, y, m, d: ([row(d)], 1))
    assert s3archive.fetch_month_counted(1, 2024, 2, workers=1) == \
           s3archive.fetch_month_counted(1, 2024, 2, workers=8)
