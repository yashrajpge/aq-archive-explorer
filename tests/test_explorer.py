"""Unit tests for the explorer engine (no network)."""
import sys, os
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from openaq_explorer import aggregate, catalog, standards
from openaq_explorer.s3archive import parse_day_csv, Coverage


def row(dt, value, param="pm25", name="Test Station, Testville - TEST-1"):
    return {"location_id": 1, "location": name, "datetime": dt,
            "lat": 1.0, "lon": 2.0, "parameter": param,
            "units": "µg/m³", "value": value}


def hourly_day(date, value):
    return [row(f"{date}T{h:02d}:00:00+00:00", value) for h in range(24)]


def test_parse_day_csv_skips_malformed():
    text = ('"location_id","sensors_id","location","datetime","lat","lon","parameter","units","value"\n'
            '1,9,"A, B - C-1","2025-01-01T00:00:00+00:00","1.0","2.0","pm25","µg/m³","10.5"\n'
            '1,9,"A, B - C-1","2025-01-01T01:00:00+00:00","1.0","2.0","pm25","µg/m³","oops"\n')
    rows = parse_day_csv(text)
    assert len(rows) == 1 and rows[0]["value"] == 10.5 and rows[0]["city" if False else "location"] == "A, B - C-1"


def test_daily_stats_full_hourly_day():
    stats = aggregate.daily_stats(hourly_day("2025-03-10", 40.0))
    assert len(stats) == 1
    s = stats[0]
    assert s.expected_samples == 24 and s.n_samples == 24
    assert s.coverage == 1.0 and s.mean == 40.0 and s.vmin == s.vmax == 40.0


def test_daily_stats_quarter_hourly():
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(24) for m in (0, 15, 30, 45)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 96 and s.coverage == 1.0


def test_exceedance_respects_coverage_floor():
    full = hourly_day("2025-03-10", 40.0)
    thin = [row(f"2025-03-11T{h:02d}:00:00+00:00", 100.0) for h in range(4)]  # 4/24 < 2/3
    stats = aggregate.daily_stats(full + thin)
    exc = aggregate.exceedance_days(stats, 35.0)
    assert [s.date for s in exc] == ["2025-03-10"]  # thin day excluded despite mean 100


def test_exceedance_threshold_boundary():
    stats = aggregate.daily_stats(hourly_day("2025-03-10", 35.0))
    assert aggregate.exceedance_days(stats, 35.0) == []  # strictly greater


def test_parse_location_name_hyphenated_provider():
    st, city, prov = catalog.parse_location_name("Karve Road Pune, Pune - MPCB-3379567")
    assert (st, city, prov) == ("Karve Road Pune", "Pune", "MPCB-3379567")


def test_parse_location_name_fallback():
    st, city, prov = catalog.parse_location_name("Plain Station")
    assert (st, city, prov) == ("Plain Station", "", "")


def test_coverage_window_str():
    c = Coverage(location_id=1, months=[(2018, 3), (2018, 4), (2025, 5)])
    assert c.window_str() == "2018-03 through 2025-05"
    assert Coverage(location_id=2).window_str() == "no archive records"


def test_flatline_day_flagged_suspect():
    stuck = hourly_day("2025-05-01", 100.0)
    s = aggregate.daily_stats(stuck)[0]
    assert s.suspect is True
    varying = [row(f"2025-05-02T{h:02d}:00:00+00:00", 50.0 + h) for h in range(24)]
    assert aggregate.daily_stats(varying)[0].suspect is False


def test_standards_registry():
    s = standards.get("us_24h")
    assert s["threshold"] == 35.0 and s["parameter"] == "pm25" and s["source_url"].startswith("https://")
    try:
        standards.get("nope")
        assert False
    except KeyError:
        pass


def test_duplicate_timestamps_weight_each_instant_once():
    rows = [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                 units="x", value=10.0) for h in range(24)]
    rows += [dict(rows[0], value=10.0), dict(rows[0], value=10.0),
             dict(rows[0], value=40.0)]  # three extra rows at 00:00
    (s,) = aggregate.daily_stats(rows)
    assert s.n_samples == 24 and s.coverage == 1
    # 00:00 averages (10+10+10+40)/4 = 17.5; 23 other hours are 10
    assert s.mean == pytest.approx((17.5 + 230) / 24)
    assert (s.vmin, s.vmax) == (10.0, 40.0)


def test_exact_duplicates_do_not_hide_stuck_sensor_or_change_mean():
    rows = [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                 units="x", value=5.0) for h in range(24)] * 2
    (s,) = aggregate.daily_stats(rows)
    assert s.mean == 5.0 and s.suspect and s.n_samples == 24


def _row(h, value, units):
    return dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                units=units, value=value)


def test_different_units_are_never_averaged_together():
    rows = [_row(h, 10.0, "µg/m³") for h in range(24)]
    rows += [_row(h, 900.0, "ppm") for h in range(24)]
    stats = aggregate.daily_stats(rows)
    assert sorted((s.units, s.mean) for s in stats) == [("ppm", 900.0), ("µg/m³", 10.0)]


def test_ugm3_spellings_are_one_unit():
    rows = [_row(0, 10.0, "µg/m³"), _row(1, 20.0, "ug/m3"), _row(2, 30.0, "μg/m³")]
    (s,) = aggregate.daily_stats(rows)
    assert s.n_samples == 3 and s.mean == 20.0 and s.units == "µg/m³"
    assert aggregate.same_units("ug/m3", "µg/m³") and not aggregate.same_units("ppm", "µg/m³")


def test_five_minute_cadence_expected_288():
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(24) for m in range(0, 60, 5)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 288 and s.n_samples == 288 and s.coverage == 1.0


def test_half_day_of_five_minute_data_is_thin_not_full():
    # Before the 5-min rung this scored 144/96 -> capped at 1.0 (full day).
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(12) for m in range(0, 60, 5)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 288 and s.n_samples == 144
    assert s.coverage == 0.5
    # and a thin 5-min day above the threshold is excluded from exceedances
    heavy = [dict(r, value=100.0) for r in rows]
    (s2,) = aggregate.daily_stats(heavy)
    assert aggregate.exceedance_days([s2], 35.0) == []


def test_ten_minute_cadence_counts_against_144():
    # A 10-min schedule has 144 slots; the discrete rungs counted it against
    # 96, so a day missing a third of its samples showed as full coverage.
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(24) for m in range(0, 60, 10)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 144 and s.n_samples == 144 and s.coverage == 1.0


def test_two_thirds_of_a_ten_minute_day_is_thin_not_full():
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(16) for m in range(0, 60, 10)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 144 and s.n_samples == 96
    assert abs(s.coverage - 2 / 3) < 1e-9


def test_one_minute_cadence_counts_against_1440():
    # A quarter day of 1-min data used to score 360/288 -> capped at 1.0.
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(6) for m in range(60)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 1440 and s.n_samples == 360
    assert s.coverage == 0.25


def test_twenty_minute_cadence_counts_against_72():
    # 20-min spacing used to fall into the 30-min rung: 48 expected, so a
    # 48-sample day showed full though it lacked a third of the schedule.
    rows = [row(f"2025-03-10T{h:02d}:{m:02d}:00+00:00", 10.0)
            for h in range(24) for m in range(0, 60, 20)]
    s = aggregate.daily_stats(rows)[0]
    assert s.expected_samples == 72 and s.n_samples == 72 and s.coverage == 1.0
