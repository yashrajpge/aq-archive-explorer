"""Offline API regression tests for pollutant-safe reference comparisons."""
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web


@pytest.fixture
def client(monkeypatch):
    def no_network(*args):
        raise AssertionError("invalid request reached archive")
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", no_network)
    web._MONTH_CACHE.clear()
    return web.app.test_client()


@pytest.mark.parametrize("path", [
    "/2025/0?standard=us_24h", "/2025/13?standard=us_24h",
    "/0/1?standard=us_24h", "/10000/1?standard=us_24h",
    "/2025/1?standard=unknown",
    "/2025/1?parameter=pm10&standard=us_24h",
    "/2025/1?parameter=pm25&standard=india_24h_pm10",
    "/2025/1?parameter=no2&standard=us_24h",
])
def test_invalid_comparisons_rejected_before_network(client, path):
    response = client.get("/api/station/1/month" + path)
    assert response.status_code == 400
    assert response.is_json and response.json["error"]


@pytest.mark.parametrize("parameter,standard,threshold", [
    ("pm25", "us_24h", 35.), ("pm25", "india_24h", 60.),
    ("pm10", "india_24h_pm10", 100.), ("pm10", "us_24h_pm10", 150.),
])
def test_matching_parameter_and_threshold(client, monkeypatch, parameter, standard, threshold):
    calls = []
    def fetch(lid, year, month, day):
        calls.append(day)
        if day != 1:
            return []
        return [dict(datetime=f"2024-02-01T{h:02d}:00:00+00:00", parameter=p,
                     units="µg/m³", value=threshold + (1 if p == parameter else 1000))
                for p in ("pm25", "pm10") for h in range(24)]
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", lambda *a: (fetch(*a), 0))
    response = client.get(f"/api/station/1/month/2024/2?parameter={parameter}&standard={standard}")
    assert response.status_code == 200
    data = response.json
    assert len(calls) == 29  # leap-year month, no invalid day requests
    assert data["standard"]["parameter"] == parameter
    assert data["standard"]["threshold"] == threshold
    assert data["n_exceedance"] == data["n_valid_days"] == 1
    assert data["days"][0]["mean"] == threshold + 1
    assert all(d["parameter"] == parameter for d in data["days"])


def test_no_standard_remains_supported(client, monkeypatch):
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", lambda *args: ([], 0))
    response = client.get("/api/station/1/month/2025/2?parameter=no2")
    assert response.status_code == 200
    assert response.json["days"] == [] and "standard" not in response.json


def test_empty_standard_param_means_no_standard(client, monkeypatch):
    # The UI's deep link sends standard= (empty) when the parameter has no
    # reference level; the API must treat it as absent, not as an unknown key.
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", lambda *args: ([], 0))
    r = client.get("/api/station/1/month/2025/2?parameter=o3&standard=")
    assert r.status_code == 200
    assert "standard" not in r.json and "n_exceedance" not in r.json


def test_days_outside_the_requested_month_are_left_out_and_reported(client, monkeypatch):
    # A UTC day file spans two local dates away from UTC: March's first file at
    # UTC-8 starts on local Feb 28, and its last file runs into local Apr 1.
    def fetch(lid, y, m, d):
        if d == 1:
            return [dict(datetime=f"2025-02-28T{h:02d}:00:00-08:00", parameter="pm25",
                         units="µg/m³", value=100.0) for h in range(8)], 0
        if d == 15:
            return [dict(datetime=f"2025-03-15T{h:02d}:00:00-08:00", parameter="pm25",
                         units="µg/m³", value=10.0) for h in range(24)], 0
        if d == 31:
            return [dict(datetime=f"2025-04-01T{h:02d}:00:00-08:00", parameter="pm25",
                         units="µg/m³", value=100.0) for h in range(24)], 0
        return [], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/1/month/2025/3?parameter=pm25&standard=us_24h").json
    assert [d["date"] for d in r["days"]] == ["2025-03-15"]
    assert r["n_days"] == 1 and r["n_edge_days_outside_month"] == 2
    # Apr 1 has full coverage and a mean above the threshold; counting it here
    # would count the same day again in the April view.
    assert r["n_exceedance"] == 0 and r["exceedance_days"] == []


def test_partial_first_day_of_the_month_is_kept(client, monkeypatch):
    # At UTC+5:30 the March 1 UTC file starts at local 05:30, so local Mar 1
    # arrives thin but real: it is a day of this month and stays.
    def fetch(lid, y, m, d):
        if d == 1:
            return [dict(datetime=f"2025-03-01T{h:02d}:30:00+05:30", parameter="pm25",
                         units="µg/m³", value=10.0) for h in range(5, 24)], 0
        return [], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/1/month/2025/3?parameter=pm25").json
    assert [d["date"] for d in r["days"]] == ["2025-03-01"]
    assert r["days"][0]["n_samples"] == 19 and r["n_edge_days_outside_month"] == 0


def test_rejected_rows_summed_across_days(client, monkeypatch):
    monkeypatch.setattr(web.s3archive, "fetch_day_counted",
                        lambda lid, y, m, d: ([], 2 if (m, d) in ((2, 1), (2, 2)) else 0))
    response = client.get("/api/station/1/month/2025/2?parameter=pm25")
    assert response.json["n_rejected_rows"] == 4


def test_other_unit_series_excluded_from_standard_comparison(client, monkeypatch):
    def fetch(lid, y, m, d):
        if d != 1:
            return []
        return [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                     units=u, value=v) for u, v in (("µg/m³", 10.0), ("ppm", 500.0))
                for h in range(24)]
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", lambda *a: (fetch(*a), 0))
    r = client.get("/api/station/1/month/2025/3?parameter=pm25&standard=us_24h").json
    assert r["n_days"] == 1 and r["days"][0]["units"] == "µg/m³"
    assert r["n_days_other_units"] == 1 and r["n_exceedance"] == 0
    plain = client.get("/api/station/1/month/2025/3?parameter=pm25").json
    assert plain["n_days"] == 2 and plain["n_days_other_units"] == 0


@pytest.mark.parametrize("exc", [
    OSError("connection reset"), TimeoutError("slow"), EOFError("truncated gzip"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte"), __import__("zlib").error("bad data"),
    ET.ParseError("no element found: line 1, column 10"),
    web.s3archive.CorruptListingError("unexpected key in archive listing"),
])
def test_archive_failures_return_json_502(client, monkeypatch, exc):
    def broken(*args):
        raise exc
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", broken)
    monkeypatch.setattr(web.s3archive, "get_coverage", broken)
    for path in ("/api/station/1/month/2025/3?parameter=pm25", "/api/station/1/coverage"):
        r = client.get(path)
        assert r.status_code == 502 and r.is_json and r.json["error"]


@pytest.mark.parametrize("body", [
    "{not json",                       # unparseable
    '{"note": "no stations key"}',      # missing the stations list
    '{"stations": [{"name": "x"}]}',    # station missing required fields
])
def test_malformed_catalog_returns_a_json_502(client, monkeypatch, tmp_path, body):
    bad = tmp_path / "catalog.json"
    bad.write_text(body)
    monkeypatch.setattr(web, "CATALOG_PATH", str(bad))
    r = client.get("/api/stations")
    assert r.status_code == 502 and r.is_json
    assert "catalog could not be read" in r.json["error"]


def test_missing_catalog_file_is_an_empty_list_not_an_error(client, monkeypatch, tmp_path):
    monkeypatch.setattr(web, "CATALOG_PATH", str(tmp_path / "absent.json"))
    r = client.get("/api/stations")
    assert r.status_code == 200 and r.json["count"] == 0 and r.json["stations"] == []


def test_non_archive_errors_keep_normal_handling(client):
    assert client.get("/api/nope").status_code == 404
    assert client.get("/api/station/x/coverage").status_code == 404
    assert client.get("/api/station/1/month/2025/13?parameter=pm25").status_code == 400


def _station_dict(i: int) -> dict:
    return {"location_id": i, "name": f"S{i}, Pune - P{i}", "station": f"S{i}",
            "city": "Pune", "provider": f"P{i}", "lat": 18.5, "lon": 73.8,
            "parameters": ["pm25"], "first_month": "2025-01",
            "last_month": "2025-03", "n_months": 3}


def test_catalog_is_parsed_once_per_file_version(client, monkeypatch, tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"stations": [_station_dict(1)]}))
    monkeypatch.setattr(web, "CATALOG_PATH", str(path))
    web._CATALOG_CACHE.update({"stamp": None, "stations": []})
    parses = []
    real = web.catalog.load_catalog
    monkeypatch.setattr(web.catalog, "load_catalog",
                        lambda p: parses.append(p) or real(p))
    # Three searches decode the catalog once: the parsed list is reused.
    for _ in range(3):
        assert client.get("/api/stations").json["count"] == 1
    assert len(parses) == 1
    # A re-harvest rewrites the file; the next request picks it up.
    path.write_text(json.dumps({"stations": [_station_dict(1), _station_dict(2)]}))
    os.utime(path, (time.time() + 5, time.time() + 5))
    assert client.get("/api/stations").json["count"] == 2
    assert len(parses) == 2


def test_repaired_catalog_is_served_after_a_malformed_one(client, monkeypatch, tmp_path):
    # A parse failure must not be cached as the answer: fixing the file has to
    # show up on the next request, not after a restart.
    path = tmp_path / "catalog.json"
    path.write_text("{not json")
    monkeypatch.setattr(web, "CATALOG_PATH", str(path))
    web._CATALOG_CACHE.update({"stamp": None, "stations": []})
    assert client.get("/api/stations").status_code == 502
    path.write_text(json.dumps({"stations": [_station_dict(1)]}))
    os.utime(path, (time.time() + 5, time.time() + 5))
    r = client.get("/api/stations")
    assert r.status_code == 200 and r.json["count"] == 1


def test_month_names_the_parameters_its_files_hold(client, monkeypatch):
    # pm25 requested for a month that only carries pm10: not an error, and the
    # response says what the month does hold so the UI can explain itself.
    def fetch(lid, y, m, d):
        if d != 1:
            return [], 0
        return [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter=p,
                     units="µg/m³", value=10.0)
                for p in ("pm10", "pm25") for h in range(24)], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/1/month/2025/3?parameter=o3").json
    assert r["n_days"] == 0 and r["available_parameters"] == ["pm10", "pm25"]
    r = client.get("/api/station/1/month/2025/3?parameter=pm25").json
    assert r["n_days"] == 1 and r["available_parameters"] == ["pm10", "pm25"]


def test_coverage_is_cached_between_requests(client, monkeypatch):
    calls = []

    def cov(lid):
        calls.append(lid)
        return web.s3archive.Coverage(location_id=lid, months=[(2025, 1), (2025, 2)])
    monkeypatch.setattr(web.s3archive, "get_coverage", cov)
    web._COVERAGE_CACHE.clear()
    for _ in range(3):
        r = client.get("/api/station/7/coverage")
        assert r.json["n_months"] == 2 and r.json["months"] == ["2025-01", "2025-02"]
    assert calls == [7]


def test_expired_coverage_entry_is_relisted(client, monkeypatch):
    calls = []

    def cov(lid):
        calls.append(lid)
        return web.s3archive.Coverage(location_id=lid, months=[(2025, 1)])
    monkeypatch.setattr(web.s3archive, "get_coverage", cov)
    web._COVERAGE_CACHE.clear()
    client.get("/api/station/7/coverage")
    web._COVERAGE_CACHE[7] = (time.monotonic() - web.COVERAGE_CACHE_TTL - 1,
                              web.s3archive.Coverage(location_id=7, months=[(2025, 1)]))
    client.get("/api/station/7/coverage")
    assert calls == [7, 7]


def test_failed_coverage_read_is_not_cached(client, monkeypatch):
    calls = []

    def broken(lid):
        calls.append(lid)
        raise OSError("archive down")
    monkeypatch.setattr(web.s3archive, "get_coverage", broken)
    web._COVERAGE_CACHE.clear()
    for _ in range(2):
        assert client.get("/api/station/7/coverage").status_code == 502
    assert calls == [7, 7]


def test_station_list_pages_with_offset(client, monkeypatch, tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"stations": [_station_dict(1), _station_dict(2), _station_dict(3)]}))
    monkeypatch.setattr(web, "CATALOG_PATH", str(path))
    web._CATALOG_CACHE.update({"stamp": None, "stations": []})
    first = client.get("/api/stations").json
    assert first["count"] == 3 and first["shown"] == 3 and first["offset"] == 0
    # The list used to end at the page size; offset reaches the rest.
    second = client.get("/api/stations?offset=2").json
    assert second["count"] == 3 and second["shown"] == 1 and second["offset"] == 2
    assert [s["location_id"] for s in second["stations"]] == [3]
    assert client.get("/api/stations?offset=99").json["shown"] == 0


@pytest.mark.parametrize("value", ["-1", "abc", "1.5"])
def test_bad_offset_is_rejected(client, value):
    r = client.get("/api/stations?offset=" + value)
    assert r.status_code == 400 and "offset" in r.json["error"]


def test_month_csv_download(client, monkeypatch, tmp_path):
    # No catalog entry: the station column stays empty instead of guessing.
    monkeypatch.setattr(web, "CATALOG_PATH", str(tmp_path / "absent.json"))
    def fetch(lid, y, m, d):
        if d != 1:
            return [], 0
        return [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                     units="µg/m³", value=10.0 + h) for h in range(24)], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/5661/month/2025/3?parameter=pm25&format=csv")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert 'filename="aq-5661-2025-03-pm25.csv"' in r.headers["Content-Disposition"]
    lines = r.get_data(as_text=True).strip().split("\n")
    assert lines[0] == ("date,parameter,units,mean,min,max,n_samples,"
                        "expected_samples,coverage,suspect,n_negative,station,"
                        "location_id,standard,n_rejected_rows")
    # No catalog entry and no standard in this request: both columns stay empty.
    assert lines[1] == ("2025-03-01,pm25,µg/m³,21.500,10.000,33.000,24,24,"
                        "1.0000,0,0,,5661,,0")
    assert len(lines) == 2


def test_csv_keeps_the_same_parameter_guard_as_json(client, monkeypatch):
    # A parameter/standard mismatch is rejected before any archive read, csv included.
    r = client.get("/api/station/1/month/2025/3?parameter=pm10&standard=us_24h&format=csv")
    assert r.status_code == 400 and r.is_json


def test_negative_readings_are_counted_per_day(client, monkeypatch):
    def fetch(lid, y, m, d):
        if d != 1:
            return [], 0
        vals = [-2.5] + [10.0] * 23
        return [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                     units="µg/m³", value=v) for h, v in enumerate(vals)], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/1/month/2025/3?parameter=pm25").json
    assert r["days"][0]["n_negative"] == 1 and r["n_days_negative"] == 1
    assert r["days"][0]["vmin"] == -2.5      # kept as archived, not clipped


def test_csv_carries_the_request_context(client, monkeypatch, tmp_path):
    # A saved file has to say what it is after it leaves the page.
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"stations": [_station_dict(5661)]}))
    monkeypatch.setattr(web, "CATALOG_PATH", str(path))
    web._CATALOG_CACHE.update({"stamp": None, "stations": []})

    def fetch(lid, y, m, d):
        if d != 1:
            return [], 1        # one rejected row, which the file must record
        return [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                     units="µg/m³", value=70.0) for h in range(24)], 1
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/5661/month/2025/3?parameter=pm25&standard=india_24h&format=csv")
    line = r.get_data(as_text=True).strip().split("\n")[1]
    assert '"S5661, Pune - P5661"' in line
    assert "India NAAQS 24h PM2.5 (60 µg/m³)" in line
    # Rejected rows are summed across the month's files, so the file records
    # them rather than showing bare numbers.
    assert int(line.rsplit(",", 1)[1]) >= 1


def test_negative_days_are_listed_by_date(client, monkeypatch):
    def fetch(lid, y, m, d):
        if d not in (1, 2):
            return [], 0
        vals = ([-2.5] + [10.0] * 23) if d == 1 else [10.0] * 24
        return [dict(datetime=f"2025-03-{d:02d}T{h:02d}:00:00+00:00", parameter="pm25",
                     units="µg/m³", value=v) for h, v in enumerate(vals)], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get("/api/station/1/month/2025/3?parameter=pm25").json
    assert r["n_days_negative"] == 1 and r["negative_days"] == ["2025-03-01"]


@pytest.mark.parametrize("asked", ["PM25", "Pm25", " pm25 "])
def test_parameter_case_and_padding_do_not_empty_the_month(client, monkeypatch, asked):
    def fetch(lid, y, m, d):
        if d != 1:
            return [], 0
        return [dict(datetime=f"2025-03-01T{h:02d}:00:00+00:00", parameter="pm25",
                     units="µg/m³", value=10.0) for h in range(24)], 0
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", fetch)
    r = client.get(f"/api/station/1/month/2025/3?parameter={asked}").json
    assert r["n_days"] == 1 and r["parameter"] == "pm25"


def test_uppercase_parameter_still_checks_the_standard(client, monkeypatch):
    def no_network(*args):
        raise AssertionError("mismatched comparison reached the archive")
    monkeypatch.setattr(web.s3archive, "fetch_day_counted", no_network)
    r = client.get("/api/station/1/month/2025/3?parameter=PM10&standard=us_24h")
    assert r.status_code == 400 and "does not match" in r.json["error"]


def test_station_search_matches_the_provider_tag(client, monkeypatch, tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"stations": [_station_dict(1), _station_dict(2)]}))
    monkeypatch.setattr(web, "CATALOG_PATH", str(path))
    web._CATALOG_CACHE.update({"stamp": None, "stations": []})
    # "P1" is only in station 1's provider tag, not in either name or city.
    r = client.get("/api/stations?q=P1").json
    assert r["count"] == 1 and r["stations"][0]["location_id"] == 1
