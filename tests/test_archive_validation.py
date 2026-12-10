"""Malformed archive records must not poison valid daily summaries."""
import csv
import io
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openaq_explorer import aggregate, s3archive
from openaq_explorer.s3archive import parse_day_csv


def csv_text(*records):
    output = io.StringIO()
    fields = ["location_id", "location", "datetime", "lat", "lon", "parameter", "units", "value"]
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for overrides in records:
        row = dict(location_id="1", location="Test", datetime="2025-03-01T00:00:00+05:30",
                   lat="18.5", lon="73.8", parameter="pm25", units="µg/m³", value="12.5")
        row.update(overrides)
        writer.writerow(row)
    return output.getvalue()


@pytest.mark.parametrize("field,value", [
    ("value", "NaN"), ("value", "inf"), ("value", "-inf"),
    ("lat", "NaN"), ("lon", "Infinity"),
    ("lat", "90.01"), ("lat", "-90.01"), ("lon", "180.01"),
    ("datetime", "not-a-date"), ("datetime", "2025-02-30T12:00:00+00:00"),
    ("datetime", "2025-03-01T12:00:00"), ("datetime", "2025-03-01"),
    ("parameter", " "), ("units", ""), ("location_id", "0"),
])
def test_invalid_record_skipped_without_losing_valid_neighbor(field, value):
    rows = parse_day_csv(csv_text({field: value}, {}))
    from openaq_explorer.s3archive import parse_day_csv_counted
    assert parse_day_csv_counted(csv_text({field: value}, {}))[1] == 1
    assert len(rows) == 1
    assert rows[0]["value"] == 12.5
    stats = aggregate.daily_stats(rows)
    assert len(stats) == 1 and math.isfinite(stats[0].mean)


def test_offsets_and_local_dates_preserved_and_z_normalized():
    rows = parse_day_csv(csv_text(
        {"datetime": "2025-03-01T00:30:00+05:30"},
        {"datetime": "2025-02-28T23:30:00-03:00"},
        {"datetime": "2025-03-01T10:00:00Z"}))
    assert rows[0]["datetime"] == "2025-03-01T00:30:00+05:30"
    assert rows[1]["datetime"] == "2025-02-28T23:30:00-03:00"
    assert rows[2]["datetime"] == "2025-03-01T10:00:00+00:00"
    assert {s.date for s in aggregate.daily_stats(rows)} == {"2025-02-28", "2025-03-01"}


def test_finite_negative_values_and_coordinate_boundaries_not_clipped():
    rows = parse_day_csv(csv_text({"value": "-1.5", "lat": "-90", "lon": "180"}))
    assert rows[0]["value"] == -1.5
    assert rows[0]["lat"] == -90 and rows[0]["lon"] == 180


def test_invalid_rows_do_not_create_exceedances_or_coverage():
    good = [{"datetime": f"2025-03-01T{h:02d}:00:00+00:00", "value": "20"}
            for h in range(24)]
    bad = [{"value": "NaN"}, {"value": "inf"}, {"datetime": "bad"}]
    stats = aggregate.daily_stats(parse_day_csv(csv_text(*(good + bad))))
    assert len(stats) == 1 and stats[0].n_samples == 24
    assert stats[0].mean == 20 and stats[0].coverage == 1
    assert aggregate.exceedance_days(stats, 35) == []


def test_counted_parse_reports_rejections_and_wrapper_matches():
    from openaq_explorer.s3archive import parse_day_csv_counted
    text = csv_text({}, {"value": "NaN"}, {"datetime": "bad"}, {"lat": "99"}, {})
    rows, rejected = parse_day_csv_counted(text)
    assert len(rows) == 2 and rejected == 3
    assert parse_day_csv(text) == rows
    assert parse_day_csv_counted(csv_text({}))[1] == 0


def test_counted_fetch_and_list_wrapper(monkeypatch):
    import gzip
    from openaq_explorer import s3archive
    monkeypatch.setattr(s3archive, "_get", lambda url: gzip.compress(
        csv_text({}, {"value": "NaN"}).encode("utf-8")))
    rows, rejected = s3archive.fetch_day_counted(1, 2025, 3, 1)
    assert len(rows) == 1 and rejected == 1
    assert s3archive.fetch_day(1, 2025, 3, 1) == rows


def test_missing_file_is_not_a_rejected_row(monkeypatch):
    import urllib.error
    from openaq_explorer import s3archive
    def missing(url):
        raise urllib.error.HTTPError(url, 404, "missing", {}, None)
    monkeypatch.setattr(s3archive, "_get", missing)
    assert s3archive.fetch_day_counted(1, 2025, 3, 1) == ([], 0)
    assert s3archive.fetch_day(1, 2025, 3, 1) == []


def test_corrupt_listing_xml_raises_instead_of_empty_coverage(monkeypatch):
    """A truncated or non-XML listing body is a corrupt archive response.
    It must surface as a parse error (mapped by the app to a 502), never as
    'no archive records' for a station that may have years of data."""
    import xml.etree.ElementTree as ET
    from openaq_explorer import catalog, s3archive
    truncated = b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Contents><Key>records/csv.gz/loc'
    monkeypatch.setattr(s3archive, "_get", lambda url: truncated)
    with pytest.raises(ET.ParseError):
        s3archive.list_months(1)
    with pytest.raises(ET.ParseError):
        catalog._list_days(1, 2025, 3)


def test_well_formed_listing_still_parses_months(monkeypatch):
    from openaq_explorer import s3archive
    body = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        '<Contents><Key>records/csv.gz/locationid=1/year=2024/month=11/location-1-20241101.csv.gz</Key></Contents>'
        '<Contents><Key>records/csv.gz/locationid=1/year=2025/month=03/location-1-20250301.csv.gz</Key></Contents>'
        '<IsTruncated>false</IsTruncated></ListBucketResult>'
    ).encode()
    monkeypatch.setattr(s3archive, "_get", lambda url: body)
    assert s3archive.list_months(1) == [(2024, 11), (2025, 3)]


def test_malformed_listing_key_raises_never_partial_coverage(monkeypatch):
    """A listing with one good and one impossible key must fail loudly (mapped
    by the app to a 502), not report only the parseable months."""
    from openaq_explorer import s3archive
    body = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        '<Contents><Key>records/csv.gz/locationid=1/year=2024/month=11/location-1-20241101.csv.gz</Key></Contents>'
        '<Contents><Key>records/csv.gz/locationid=1/year=2024/month=99/location-1-20249901.csv.gz</Key></Contents>'
        '<IsTruncated>false</IsTruncated></ListBucketResult>'
    ).encode()
    monkeypatch.setattr(s3archive, "_get", lambda url: body)
    with pytest.raises(s3archive.CorruptListingError):
        s3archive.list_months(1)
    # and it is an OSError, so the app's archive-failure handler maps it to 502
    assert issubclass(s3archive.CorruptListingError, OSError)


def test_missing_key_segments_raise_instead_of_crashing(monkeypatch):
    from openaq_explorer import s3archive
    body = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        '<Contents><Key>records/csv.gz/locationid=1/README</Key></Contents>'
        '<IsTruncated>false</IsTruncated></ListBucketResult>'
    ).encode()
    monkeypatch.setattr(s3archive, "_get", lambda url: body)
    with pytest.raises(s3archive.CorruptListingError):
        s3archive.list_months(1)


def test_list_days_rejects_impossible_day_keys(monkeypatch):
    from openaq_explorer import catalog, s3archive
    body = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        '<Contents><Key>records/csv.gz/locationid=1/year=2025/month=03/location-1-20250340.csv.gz</Key></Contents>'
        '<IsTruncated>false</IsTruncated></ListBucketResult>'
    ).encode()
    monkeypatch.setattr(s3archive, "_get", lambda url: body)
    with pytest.raises(s3archive.CorruptListingError):
        catalog._list_days(1, 2025, 3)


def test_rows_for_another_location_are_rejected_not_mixed(monkeypatch):
    # A day file belongs to one location; a foreign row is archive trouble, not
    # a reading of this station.
    import gzip
    text = csv_text({}, {"location_id": "2"})
    monkeypatch.setattr(s3archive, "_get", lambda url: gzip.compress(text.encode()))
    rows, rejected = s3archive.fetch_day_counted(1, 2025, 3, 1)
    assert [r["location_id"] for r in rows] == [1]
    assert rejected == 1


def test_a_missing_day_file_is_empty_not_a_rejection(monkeypatch):
    import urllib.error
    def missing(url):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    monkeypatch.setattr(s3archive, "_get", missing)
    assert s3archive.fetch_day_counted(1, 2025, 3, 1) == ([], 0)
