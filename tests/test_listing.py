"""Listing parsing: malformed keys must fail loudly as CorruptListingError
(which the app maps to an honest JSON 502), never as an unhandled 500."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openaq_explorer import catalog, s3archive

NS_DECL = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
VALID_DAY_KEY = "records/csv.gz/locationid=1/year=2025/month=03/location-1-20250301.csv.gz"


def listing_xml(*key_inner):
    """A one-page listing; pass each key's inner text ('' yields an empty Key)."""
    ks = "".join(f"<Key>{k}</Key>" for k in key_inner)
    return (f'<?xml version="1.0"?><ListBucketResult {NS_DECL}>'
            f"<IsTruncated>false</IsTruncated>{ks}</ListBucketResult>").encode()


def test_valid_month_listing_parses(monkeypatch):
    monkeypatch.setattr(s3archive, "_get", lambda url: listing_xml(VALID_DAY_KEY))
    assert s3archive.list_months(1) == [(2025, 3)]


def test_empty_key_element_raises_corrupt_listing(monkeypatch):
    # An empty <Key/> parses with text=None; None.split would be an
    # AttributeError, which must not escape as an unhandled 500.
    monkeypatch.setattr(s3archive, "_get", lambda url: listing_xml(VALID_DAY_KEY, ""))
    with pytest.raises(s3archive.CorruptListingError):
        s3archive.list_months(1)


def test_empty_key_element_in_day_listing_raises_corrupt_listing(monkeypatch):
    monkeypatch.setattr(s3archive, "_get", lambda url: listing_xml(VALID_DAY_KEY, ""))
    with pytest.raises(s3archive.CorruptListingError):
        catalog._list_days(1, 2025, 3)
