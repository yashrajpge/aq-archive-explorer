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


def listing_xml_paged(keys, truncated, token=None):
    ks = "".join(f"<Key>{k}</Key>" for k in keys)
    tok = f"<NextContinuationToken>{token}</NextContinuationToken>" if token else ""
    return (f'<?xml version="1.0"?><ListBucketResult {NS_DECL}>'
            f"<IsTruncated>{str(truncated).lower()}</IsTruncated>{ks}{tok}"
            f"</ListBucketResult>").encode()


def test_truncated_listing_without_token_is_corrupt_not_complete(monkeypatch):
    # Stopping here would undercount the station's months and show a shorter
    # coverage window than the archive really has.
    monkeypatch.setattr(s3archive, "_get",
                        lambda url: listing_xml_paged([VALID_DAY_KEY], True))
    with pytest.raises(s3archive.CorruptListingError):
        s3archive.list_months(1)


def test_continuation_token_is_followed_to_the_next_page(monkeypatch):
    page2_key = "records/csv.gz/locationid=1/year=2025/month=07/location-1-20250701.csv.gz"
    pages = iter([
        listing_xml_paged([VALID_DAY_KEY], True, token="tok-2"),
        listing_xml_paged([page2_key], False),
    ])
    urls = []
    def fake_get(url):
        urls.append(url)
        return next(pages)
    monkeypatch.setattr(s3archive, "_get", fake_get)
    assert s3archive.list_months(1) == [(2025, 3), (2025, 7)]
    assert len(urls) == 2 and "continuation-token=tok-2" in urls[1]
