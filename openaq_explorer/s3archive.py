"""Keyless access to the OpenAQ open-data archive on S3.

The archive (https://openaq-data-archive.s3.amazonaws.com) is part of the
AWS Open Data program: listing and object GETs need no credentials. The
OpenAQ v3 REST API, by contrast, requires an API key (401 without one) and
is NOT used here.

Record layout:
  records/csv.gz/locationid={id}/year={yyyy}/month={mm}/location-{id}-{yyyymmdd}.csv.gz

Each day file is a gzipped CSV with columns:
  location_id, sensors_id, location, datetime, lat, lon, parameter, units, value
"""
from __future__ import annotations

import gzip
import http.client
import io
import math
import time
from datetime import datetime
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

BUCKET = "https://openaq-data-archive.s3.amazonaws.com"
NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"

UA = {"User-Agent": "aq-archive-explorer/0.1 (historical research; OpenAQ open-data archive)"}


@dataclass
class Coverage:
    """Archive coverage for one location: which year-months have day files."""
    location_id: int
    months: list[tuple[int, int]] = field(default_factory=list)  # sorted (year, month)

    @property
    def first(self) -> tuple[int, int] | None:
        return self.months[0] if self.months else None

    @property
    def last(self) -> tuple[int, int] | None:
        return self.months[-1] if self.months else None

    def window_str(self) -> str:
        if not self.months:
            return "no archive records"
        (y1, m1), (y2, m2) = self.months[0], self.months[-1]
        return f"{y1}-{m1:02d} through {y2}-{m2:02d}"


class CorruptListingError(OSError):
    """A listing key whose shape the archive record layout cannot produce.

    Subclasses OSError so the app maps it to the same JSON 502 as other
    unreadable-archive failures. It must be raised, never skipped: silently
    dropping a malformed key could undercount a station's months and show a
    shorter coverage window than the archive really has.
    """


RETRY_STATUS = {429, 500, 502, 503, 504}   # S3 answers 503 SlowDown under load
ATTEMPTS = 3
RETRY_AFTER_CAP = 5.0     # seconds; a header must not stall a request for minutes
_sleep = time.sleep


def _retry_delay(exc: "urllib.error.HTTPError | None", attempt: int) -> float:
    """Seconds to wait before the next try.

    A 429 or 503 that names Retry-After is the archive saying when to come back,
    so honour it, capped at RETRY_AFTER_CAP. An HTTP-date or junk value cannot
    be read as a number and falls back to the fixed backoff (0.5 s, then 1 s),
    which is also what a plain transient error gets.
    """
    if exc is not None:
        raw = (exc.headers or {}).get("Retry-After")
        if raw is not None:
            try:
                return max(0.0, min(float(raw), RETRY_AFTER_CAP))
            except (TypeError, ValueError):
                pass
    return 0.5 * 2 ** attempt


MAX_RESPONSE_BYTES = 24 * 1024 * 1024   # real bodies are far smaller (see README)


class ResponseTooLarge(OSError):
    """An archive response bigger than any real one.

    Read with a cap so a wrong URL that answers with a huge body cannot take
    the process down with it. Subclasses OSError so the app still answers a
    JSON 502, and it is never retried: the same body would come back.
    """


def _get(url: str, timeout: float = 30.0) -> bytes:
    """GET with up to ATTEMPTS tries on transient failures (timeouts, dropped
    connections, short reads, HTTP 429/5xx), backing off 0.5s then 1s. Other
    HTTP errors, including 404, are raised at once. After the last try the
    failure is raised as an OSError so callers see one error family. A body
    above MAX_RESPONSE_BYTES is refused rather than held in memory."""
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(ATTEMPTS):
        retry_exc = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read(MAX_RESPONSE_BYTES + 1)   # one byte past the cap
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or attempt == ATTEMPTS - 1:
                raise
            retry_exc = e
        except (OSError, http.client.HTTPException) as e:
            if attempt == ATTEMPTS - 1:
                if isinstance(e, OSError):
                    raise
                raise ConnectionError(f"incomplete archive response: {e!r}") from e
        else:
            if len(body) > MAX_RESPONSE_BYTES:
                raise ResponseTooLarge(
                    f"archive response larger than {MAX_RESPONSE_BYTES} bytes: {url}")
            return body
        _sleep(_retry_delay(retry_exc, attempt))
    raise AssertionError("unreachable")


def list_months(location_id: int) -> list[tuple[int, int]]:
    """All (year, month) prefixes with day files for a location.

    One HTTP request per pagination page (1000 keys/page; day files for one
    location rarely exceed that per page, so usually exactly 1 request).
    """
    prefix = f"records/csv.gz/locationid={location_id}/"
    months: set[tuple[int, int]] = set()
    token = ""
    while True:
        url = f"{BUCKET}/?list-type=2&prefix={prefix}&max-keys=1000"
        if token:
            url += f"&continuation-token={urllib.parse.quote(token)}"
        root = ET.fromstring(_get(url))
        for key in root.iter(NS + "Key"):
            # records/csv.gz/locationid=ID/year=YYYY/month=MM/location-...csv.gz
            try:
                parts = key.text.split("/")
                y = int(parts[3].split("=")[1])
                m = int(parts[4].split("=")[1])
                if not (1 <= m <= 12):
                    raise ValueError("month out of range")
            except (IndexError, ValueError, AttributeError) as e:
                # AttributeError covers an empty <Key/> element (text is None).
                raise CorruptListingError(
                    f"unexpected key in archive listing: {key.text!r}") from e
            months.add((y, m))
        trunc = root.find(NS + "IsTruncated")
        if trunc is not None and trunc.text == "true":
            tok = root.find(NS + "NextContinuationToken")
            token = tok.text if tok is not None else ""
            if not token:
                # A truncated listing without a continuation token is corrupt,
                # not the end of the station's records: stopping here would
                # undercount the months and show a shorter coverage window.
                raise CorruptListingError(
                    "truncated archive listing without a continuation token")
        else:
            break
    return sorted(months)


def get_coverage(location_id: int) -> Coverage:
    return Coverage(location_id=location_id, months=list_months(location_id))


def fetch_day(location_id: int, year: int, month: int, day: int) -> list[dict]:
    """Valid rows only; see fetch_day_counted for the rejected-row count."""
    return fetch_day_counted(location_id, year, month, day)[0]


def fetch_day_counted(location_id: int, year: int, month: int, day: int) -> tuple[list[dict], int]:
    """Return (valid rows, rejected row count); a missing file gives ([], 0).

    A day file belongs to one location, so a row carrying another location_id
    means the archive served something else: those rows are dropped and counted
    as rejected rather than folded into this station's means, coverage or
    exceedance counts.
    """
    key = (f"records/csv.gz/locationid={location_id}/year={year:04d}/"
           f"month={month:02d}/location-{location_id}-{year:04d}{month:02d}{day:02d}.csv.gz")
    url = f"{BUCKET}/{key}"
    try:
        raw = _get(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return [], 0
        raise
    text = gzip.decompress(raw).decode("utf-8")
    rows, rejected = parse_day_csv_counted(text)
    kept = [r for r in rows if r["location_id"] == location_id]
    return kept, rejected + len(rows) - len(kept)


MONTH_WORKERS = 6   # bounded: polite to the public bucket, ~6x fewer serial waits


def _fetch_days(location_id: int, days: list[tuple[int, int, int]],
                workers: int) -> tuple[list[dict], int]:
    """Fetch the given (year, month, day) files concurrently; all-or-nothing."""
    from concurrent.futures import ThreadPoolExecutor
    rows, rejected = [], 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(fetch_day_counted, location_id, y, m, d) for (y, m, d) in days]
        try:
            for f in futures:
                day_rows, day_rejected = f.result()
                rows.extend(day_rows)
                rejected += day_rejected
        except BaseException:
            for f in futures:
                f.cancel()
            raise
    return rows, rejected


def fetch_month_counted(location_id: int, year: int, month: int,
                        workers: int = MONTH_WORKERS) -> tuple[list[dict], int]:
    """Fetch every day file of a month, plus the boundary files a station needs.

    How a day file is grouped depends on the provider: Karve Road Pune's
    2025-03-01 file holds only local 2025-03-01 rows at +05:30, while other
    stations' files are UTC days. When the month's own files are UTC days, a
    month's first and last local days are split across them - at +05:30 local
    March 1 00:00-05:29 lives in the February 28 file, at -08:00 local March 31
    16:00-23:59 lives in the April 1 file - so both neighbouring files are then
    fetched to complete those two days. A local date outside the month in the
    month's own files is the evidence of that split; without it the files
    already hold whole local days and nothing extra is read.

    Returns (rows in calendar-day order, total rejected rows). A missing
    neighbour is simply absent: its hours show up as lower coverage on the edge
    day instead of the day silently looking complete. All-or-nothing: the first
    failure cancels the files not yet started and is raised, so a partial month
    is never returned.
    """
    import calendar
    from datetime import date, timedelta
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    month_days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    rows, rejected = _fetch_days(
        location_id, [(d.year, d.month, d.day) for d in month_days], workers)
    lo, hi = first.isoformat(), last.isoformat()
    if all(lo <= r["datetime"][:10] <= hi for r in rows):
        return rows, rejected   # the files already hold whole local days
    before, next_ = [], []
    for edge, delta, target in ((first, -1, before), (last, 1, next_)):
        try:
            day = edge + timedelta(days=delta)
        except (OverflowError, ValueError):
            continue            # year 1 and year 9999 have no neighbouring day
        target.append((day.year, day.month, day.day))
    prev_rows, prev_rejected = _fetch_days(location_id, before, workers) if before else ([], 0)
    next_rows, next_rejected = _fetch_days(location_id, next_, workers) if next_ else ([], 0)
    return (prev_rows + rows + next_rows,
            rejected + prev_rejected + next_rejected)


def parse_day_csv(text: str) -> list[dict]:
    """Valid rows only; see parse_day_csv_counted."""
    return parse_day_csv_counted(text)[0]


def parse_day_csv_counted(text: str) -> tuple[list[dict], int]:
    """Parse archive rows, skipping malformed or non-finite records.

    Require a timezone-aware ISO timestamp and finite values/coordinates.
    Preserve the local date and offset; do not convert timestamps to UTC.
    Negative finite measurements remain visible, not silently clipped.
    """
    import csv
    rows, rejected = [], 0
    reader = csv.DictReader(io.StringIO(text))
    for r in reader:
        try:
            timestamp = r["datetime"].strip()
            # Python 3.10 does not accept Z, so normalize only its spelling.
            timestamp = timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
            parsed = datetime.fromisoformat(timestamp)
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                rejected += 1
                continue
            value, lat, lon = float(r["value"]), float(r["lat"]), float(r["lon"])
            if not all(math.isfinite(v) for v in (value, lat, lon)):
                rejected += 1
                continue
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                rejected += 1
                continue
            location_id = int(r["location_id"])
            parameter, units = r["parameter"].strip(), r["units"].strip()
            if location_id <= 0 or not parameter or not units:
                rejected += 1
                continue
            rows.append({
                "location_id": location_id,
                "location": r["location"],
                "datetime": parsed.isoformat(),
                "lat": lat,
                "lon": lon,
                "parameter": parameter,
                "units": units,
                "value": value,
            })
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            rejected += 1
            continue
    return rows, rejected


import urllib.parse  # noqa: E402  (kept at bottom to keep the header docs prominent)
