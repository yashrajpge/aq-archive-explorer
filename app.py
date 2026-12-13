"""Air Quality Archive Explorer - Flask app.

Serves the single-page UI and a small JSON API over the keyless OpenAQ
open-data archive (historical records only - every station surface shows
the archive's actual coverage window, never a 'live' claim).

Run:  python app.py  ->  http://localhost:5000
"""
import glob
import os
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from flask import Flask, Response, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from openaq_explorer import aggregate, catalog, s3archive, standards

BASE = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH = os.path.join(BASE, "data", "catalog.json")

app = Flask(__name__)

# In-process cache for month fetches. One "Load month" reads ~30 archive day
# files; toggling the parameter or reference level must not read them again.
# Past months are effectively immutable, and a live month may lag new archive
# files by up to MONTH_CACHE_TTL seconds.
MONTH_CACHE_TTL = 600        # seconds
MONTH_CACHE_MAX = 32         # distinct station-months held at once
_MONTH_CACHE: dict = {}      # (location_id, year, month) -> (stored_at, result)
_MONTH_CACHE_LOCK = threading.Lock()


def _fetch_month_counted(lid: int, year: int, month: int):
    """fetch_month_counted with a bounded TTL cache; failures are never cached."""
    key = (lid, year, month)
    with _MONTH_CACHE_LOCK:
        hit = _MONTH_CACHE.get(key)
        if hit is not None and time.monotonic() - hit[0] < MONTH_CACHE_TTL:
            return hit[1]
    result = s3archive.fetch_month_counted(lid, year, month)
    with _MONTH_CACHE_LOCK:
        if len(_MONTH_CACHE) >= MONTH_CACHE_MAX and key not in _MONTH_CACHE:
            oldest = min(_MONTH_CACHE, key=lambda k: _MONTH_CACHE[k][0])
            del _MONTH_CACHE[oldest]
        # Stamped when stored, not when the read began: a 30-second archive
        # read used to shave 30 seconds off its own cache lifetime.
        _MONTH_CACHE[key] = (time.monotonic(), result)
    return result


COVERAGE_CACHE_TTL = 600      # seconds
COVERAGE_CACHE_MAX = 64       # distinct stations held at once
_COVERAGE_CACHE: dict = {}    # location_id -> (stored_at, Coverage)
_COVERAGE_CACHE_LOCK = threading.Lock()


def _coverage_cached(lid: int):
    """get_coverage with the same bounded TTL policy as month reads."""
    with _COVERAGE_CACHE_LOCK:
        hit = _COVERAGE_CACHE.get(lid)
        if hit is not None and time.monotonic() - hit[0] < COVERAGE_CACHE_TTL:
            return hit[1]
    cov = s3archive.get_coverage(lid)
    with _COVERAGE_CACHE_LOCK:
        if len(_COVERAGE_CACHE) >= COVERAGE_CACHE_MAX and lid not in _COVERAGE_CACHE:
            oldest = min(_COVERAGE_CACHE, key=lambda k: _COVERAGE_CACHE[k][0])
            del _COVERAGE_CACHE[oldest]
        _COVERAGE_CACHE[lid] = (time.monotonic(), cov)
    return cov


_CATALOG_CACHE: dict = {"stamp": None, "stations": []}
_CATALOG_LOCK = threading.Lock()


def _catalog_stamp() -> tuple:
    """Identity of the catalog files on disk: path, mtime and size of each.

    The catalog is split across part files, so a stamp that watched only
    catalog.json would miss a re-harvest that rewrote a part. Stat costs are
    trivial next to decoding ~1600 stations, and a changed stamp is the only
    thing that invalidates the parsed list.
    """
    stamp = []
    for name in sorted(glob.glob(os.path.join(os.path.dirname(CATALOG_PATH), "catalog*.json"))):
        try:
            st = os.stat(name)
        except OSError:
            continue        # vanished between glob and stat: next request re-stamps
        stamp.append((os.path.abspath(name), st.st_mtime_ns, st.st_size))
    return tuple(stamp)


def _catalog():
    """Parsed catalog, decoded once per catalog file version.

    /api/stations re-parsed the whole catalog (and its part files) on every
    request, so each keystroke in the search box decoded ~1600 stations. The
    parsed list is now kept until the files change. A parse failure is never
    cached: a malformed catalog answers 502 every time until it is re-harvested.
    """
    if not os.path.exists(CATALOG_PATH):
        return []
    stamp = _catalog_stamp()
    with _CATALOG_LOCK:
        if _CATALOG_CACHE["stamp"] == stamp:
            return _CATALOG_CACHE["stations"]
    stations = catalog.load_catalog(CATALOG_PATH)
    with _CATALOG_LOCK:
        _CATALOG_CACHE["stamp"] = stamp
        _CATALOG_CACHE["stations"] = stations
    return stations


@app.errorhandler(Exception)
def archive_failure(exc):
    """Network, timeout or corrupt-file failures from the archive become a JSON
    502 the UI can show, instead of an HTML 500 page. A listing whose body is
    truncated or not XML at all (ET.ParseError) is a corrupt archive response,
    not proof the station has no records, so it maps to the same 502. Other
    errors, including HTTP errors raised by Flask itself, keep their normal
    handling."""
    if request.path.startswith("/api/") and isinstance(
            exc, (OSError, EOFError, UnicodeDecodeError, zlib.error, ET.ParseError)):
        return jsonify(error="The archive could not be read right now. "
                             "Try again; no partial month is shown."), 502
    if isinstance(exc, HTTPException):
        return exc
    raise exc


@app.get("/")
def index():
    return send_file(os.path.join(BASE, "ui.html"))


@app.get("/api/standards")
def api_standards():
    return jsonify({k: v for k, v in standards.STANDARDS.items()})


@app.get("/api/stations")
def api_stations():
    """Stations from the harvested catalog: optional ?q= name/city filter and
    ?offset= to page past the first slice."""
    q = (request.args.get("q") or "").strip().lower()
    raw_offset = request.args.get("offset")
    try:
        offset = int(raw_offset) if raw_offset not in (None, "") else 0
    except (TypeError, ValueError):
        return jsonify(error="offset must be a whole number of stations, 0 or more"), 400
    if offset < 0:
        return jsonify(error="offset must be a whole number of stations, 0 or more"), 400
    try:
        stations = _catalog()
    except (ValueError, KeyError, TypeError, OSError):
        # A malformed or unreadable catalog file (bad JSON, no "stations" key,
        # unexpected fields, a missing part file) is a broken file, not an
        # archive outage: say what it is instead of a bare 500.
        return jsonify(error="The station catalog could not be read. It may be malformed; "
                             "re-harvest it with scripts/bootstrap_catalog.py."), 502
    out = []
    for s in stations:
        # Match the provider tag and the bare station name too: "MPCB-3379567"
        # is how a station is identified in the archive, and it used to match
        # nothing at all.
        haystack = f"{s.name} {s.station} {s.city} {s.provider}".lower()
        if q and q not in haystack:
            continue
        out.append(s.to_json())
    total = len(out)
    # A page stays small so the landing page is light on big catalogs; offset
    # is how a caller reaches the rest instead of the list ending silently.
    page_size = min(total, 200) if q else min(total, 60)
    page = out[offset:offset + page_size]
    return jsonify({"count": total, "shown": len(page), "offset": offset,
                    "stations": page})


@app.get("/api/station/<int:lid>/coverage")
def api_coverage(lid: int):
    """Month-granular coverage from the archive, cached for COVERAGE_CACHE_TTL.

    One listing request per station is cheap, but clicking a station, a station
    link, or the same station again re-listed it every time. Coverage is
    month-granular and gains a month only when the archive publishes one, so a
    short cache is safe; failures are never cached.
    """
    cov = _coverage_cached(lid)
    return jsonify({
        "location_id": lid,
        "window": cov.window_str(),
        "n_months": len(cov.months),
        "months": [f"{y}-{m:02d}" for (y, m) in cov.months],
    })


def _station_name(lid: int) -> str:
    """Name from the harvested catalog, or "" when the catalog does not know it.

    The catalog is a sample of the archive, so an unknown location is normal and
    must not turn a download into an error.
    """
    try:
        for s in _catalog():
            if s.location_id == lid:
                return s.name
    except (ValueError, KeyError, TypeError, OSError):
        return ""
    return ""


def _month_csv(out: dict) -> Response:
    """A month's daily stats as CSV: the same numbers the UI shows, as a file.

    Each row repeats the request's own context (station, location, standard,
    rejected rows) so a saved file still says what it is after it leaves the
    page. Repeating it per row keeps the file plain CSV - no comment lines that
    a spreadsheet would render as data - at the cost of a few repeated cells.
    """
    import csv
    import io
    station = _station_name(out["location_id"])
    standard = out["standard"]["label"] if out.get("standard") else ""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["date", "parameter", "units", "mean", "min", "max",
                "n_samples", "expected_samples", "coverage", "suspect",
                "n_negative", "station", "location_id", "standard",
                "n_rejected_rows"])
    for d in out["days"]:
        w.writerow([d["date"], d["parameter"], d["units"],
                    f"{d['mean']:.3f}", f"{d['vmin']:.3f}", f"{d['vmax']:.3f}",
                    d["n_samples"], d["expected_samples"],
                    f"{d['coverage']:.4f}", int(d["suspect"]),
                    d.get("n_negative", 0), station, out["location_id"],
                    standard, out["n_rejected_rows"]])
    name = (f"aq-{out['location_id']}-{out['year']:04d}-{out['month']:02d}-"
            f"{out['parameter']}.csv")
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/station/<int:lid>/month/<int:year>/<int:month>")
def api_month(lid: int, year: int, month: int):
    """Daily aggregates for one station-month, one parameter.

    Reads the month's UTC day files plus the two boundary files, then regroups
    by each row's local date, so the month's first and last local days are
    complete (their remaining hours sit in the neighbouring UTC files). Days
    whose local date falls outside this month are left out and counted.
    """
    # Archive parameter names are lowercase. A deep link or a typed parameter
    # in another case used to match nothing and read as an empty month.
    param = (request.args.get("parameter") or "pm25").strip().lower()
    standard = request.args.get("standard")
    # Reject invalid comparisons before doing any archive requests.
    if not (1 <= year <= 9999 and 1 <= month <= 12):
        return jsonify(error="year must be 1-9999 and month must be 1-12"), 400
    st = None
    if standard:
        try:
            st = standards.get(standard)
        except KeyError:
            return jsonify(error="unknown standard", choices=sorted(standards.STANDARDS)), 400
        if st["parameter"].lower() != param:
            return jsonify(error="standard does not match requested parameter",
                           parameter=param, standard_parameter=st["parameter"]), 400
    rows, rejected = _fetch_month_counted(lid, year, month)
    # A UTC day file spans two local dates for any station away from UTC, so the
    # month's first file can hold the previous month's last local day and the
    # last file the next month's first. Those days belong to the neighbouring
    # month's view: labelled here they would show the wrong month, and one that
    # reaches 2/3 coverage on both sides of the boundary would be counted as an
    # exceedance day twice, once in each month's response.
    prefix = f"{year:04d}-{month:02d}-"
    all_stats = aggregate.daily_stats(rows)
    month_stats = [s for s in all_stats if s.date.startswith(prefix)]
    n_edge_outside = len(all_stats) - len(month_stats)
    stats = [s for s in month_stats if s.parameter.lower() == param]
    # Which parameters the month's files actually hold: a station can measure
    # pm10 here and not pm25, and an empty chart with no explanation is the
    # worst answer to that. A valid parameter with no series is not an error.
    available_parameters = sorted({s.parameter for s in month_stats})
    n_other_units = 0
    if st is not None:
        # A threshold in one unit must never be compared with values in another.
        matching = [s for s in stats if aggregate.same_units(s.units, st["units"])]
        n_other_units = len(stats) - len(matching)
        stats = matching
    out = {
        "location_id": lid, "year": year, "month": month, "parameter": param,
        "days": [s.__dict__ for s in stats],
        "n_days": len(stats),
        # all parameters in the month files, not only the requested one
        "n_rejected_rows": rejected,
        "n_days_other_units": n_other_units,
        # day-series dropped because their local date is outside this month
        "n_edge_days_outside_month": n_edge_outside,
        # every parameter the month's files hold, whatever was requested
        "available_parameters": available_parameters,
    }
    out["n_suspect"] = sum(1 for s in stats if s.suspect)
    if st is not None:
        exc = aggregate.exceedance_days(stats, st["threshold"])
        out["standard"] = st
        out["exceedance_days"] = [s.date for s in exc]
        out["n_exceedance"] = len(exc)
        out["n_valid_days"] = sum(1 for s in stats if s.coverage >= 2 / 3)
        out["n_suspect_exceedance"] = sum(1 for s in exc if s.suspect)
    # Negative readings are physically impossible for a mass concentration but
    # do appear in archived files; they are kept as archived, and this makes
    # them visible per month instead of only inside the daily rows.
    out["n_days_negative"] = sum(1 for s in stats if s.n_negative)
    # Which days, not just how many: a count alone sends the reader hunting
    # through the table for a negative minimum.
    out["negative_days"] = [s.date for s in stats if s.n_negative]
    if (request.args.get("format") or "").strip().lower() == "csv":
        return _month_csv(out)
    return jsonify(out)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
