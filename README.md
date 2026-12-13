# Air Quality Archive Explorer

Browse historical air-quality measurements from the **OpenAQ open-data archive**, station
by station, with each station's actual data coverage shown up front. Historical data,
honestly labeled: this tool never claims live or current conditions - every station
surface shows the exact months the archive holds for it, staleness badges mark how old
the most recent archived month is, and data-quality warning signs are flagged instead of
hidden.

<img width="1280" alt="Station detail view: one month of daily PM2.5 at Karve Road Pune with the India 24-hour threshold, per-day coverage, and quality flags" src="https://github.com/user-attachments/assets/c83d0ef0-5e42-4a84-a1d6-f5b4ed7d0338">

## What it does

- **Coverage first.** For any station, one archive listing request returns the exact set
  of months with records (e.g. Karve Road Pune: 43 months, 2018-03 through 2025-05, with
  the 2023-24 gap visible). Staleness badges: green (data through last ~2 months), amber
  (≤ 1 year old), red (older).
- **Daily detail on demand.** Pick a station and month: the app reads that month's
  day-files from the archive (plus a neighbouring file when a station's day files are not
  whole local days) and shows daily mean/min/max with per-day sample counts
  and sampling coverage (coverage is cadence-aware: the day's expected sample count
  is derived from its observed spacing - hourly, 30-min, 15-min, 10-min, 5-min,
  1-min and any other sub-hourly schedule each count against their own full-day
  total, so a half day of 5-minute data shows as thin, not full).
- **Exceedance counting against named reference levels.** US EPA 24h PM2.5 (35 µg/m³),
  WHO 2021 24h PM2.5 (15 µg/m³), India NAAQS 24h PM2.5 (60 µg/m³) and PM10 (100 µg/m³),
  US EPA 24h PM10 (150 µg/m³) - each with its source. These are daily screening levels,
  not regulatory determinations (the legal standards have statistical forms, e.g. the US
  level is a 98th percentile over 3 years, that this tool does not compute). Days below
  2/3 sampling coverage are excluded from counting, mirroring the ≥16-of-24-hours
  convention used for 24-hour sub-indices. A parameter with no reference level
  (e.g. ozone) shows its daily stats plainly, without exceedance counting.
- **Quality flags, not silent cleanup.** Days with one constant reading at ≥90% coverage
  (a stuck-sensor sign) and days peaking above 1000 µg/m³ (beyond standard AQI scales,
  likely sensor faults) are flagged amber and called out in the summary - shown as
  archived, never silently dropped. Real example found while building this: a station
  whose archived PM2.5 reads a constant 100.0 µg/m³ for most of a month.
- **Shareable station links.** `#station=<locationId>` opens a station directly,
  `#station=<id>&month=YYYY-MM` also loads a month, e.g.
  `http://localhost:5000/#station=5661&month=2025-03`.

## Why the archive and not the API

The OpenAQ v3 REST API requires an API key (it answers 401 without one). The
[open-data archive on S3](https://openaq-data-archive.s3.amazonaws.com) is part of the
AWS Open Data program and needs no credentials, so this tool - including its station
catalog - is built entirely from keyless archive listings and object reads. The shipped
catalog (`data/catalog.json` plus its listed part file, 1573 unique stations across
141 named cities, harvested 2026-11-19) is a
**sample** of the archive, not a complete directory; re-probe any location id live, or
regenerate a bigger sample with the bootstrap script.

## Measured example (real output, 2026-11-17)

Karve Road Pune (location 5661, provider tag MPCB-3379567), parameter pm25,
month 2025-03, standard India NAAQS 24h PM2.5 (60 µg/m³):

- Archive coverage: **43 months, 2018-03 through 2025-05**
- **31 local days** read from 31 day-files; **29 days** with ≥2/3 sampling coverage
- **12 days above 60 µg/m³** among the valid days; 2 thin days excluded from counting
- **3 suspect days** (constant reading all day) flagged
- 2 days (2025-03-05/06) peaked at 3344.8 µg/m³ - beyond standard scales, flagged as
  likely sensor faults and shown as archived

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py          # http://localhost:5000
```

Tests (no network needed):

```bash
python -m pytest tests/ -q     # 142 tests
```

Every push and pull request runs the same suite on GitHub Actions against Python 3.10
and 3.12 ([workflow](.github/workflows/tests.yml), [runs](../../actions)); 3.10 is the
oldest supported spelling because the parser normalizes the "Z" timestamp suffix that
3.10's `fromisoformat` rejects.

Regenerate or enlarge the station catalog (reads only the keyless archive):

```bash
python scripts/bootstrap_catalog.py --sample 400 --seed 7
# Resume with the same seed-ID list and a persistent checkpoint:
python scripts/bootstrap_catalog.py --resume --sample 300 --seed 42 \
  --ids-file ../location_ids.json --checkpoint ../harvest_checkpoint.json
```

Supply a JSON array of location IDs with `--ids-file`; the seed list and checkpoint
are local inputs, not bundled with the repository. The summary distinguishes
accepted PM probes, unique stations added, existing stations refreshed, duplicate
results, empty responses, non-PM locations and retryable failures. Transient probe
errors stay out of the checkpoint so a later resume retries them. Empty responses
and non-PM locations are checkpointed; use a new checkpoint to recheck those later.
Seed IDs are normalized to integers and deduplicated before sampling.

The checkpoint is saved after a completed batch, not after every request. An
interrupted batch is re-probed on resume. Checkpoints created by older versions
may already contain failed IDs; the new retry behavior cannot identify those
retroactively. Start with a fresh checkpoint if that matters for your harvest.

## Pollutant-safe reference comparisons

The month view only offers reference levels matching the selected parameter.
Changing parameters clears the previous chart and summary; a result still loading
for the previous selection is ignored. Parameters without a reference level show
an explanation rather than a comparison against another pollutant's threshold.

A month response also names every parameter its files hold (`available_parameters`).
Asking for a parameter the month does not carry is not an error: the API answers 200 with
zero days plus that list, and the UI says which parameters the month does hold instead of
drawing an empty chart. On the real archive, location 5661 for 2025-03 holds nine
parameters (co, no, no2, o3, pm10, pm25, relativehumidity, so2, temperature); a request for
`pm1` there returns zero days and that list.

A parameter is matched without regard to case or surrounding spaces: `parameter=PM25` returns
the same month as `pm25` and reports the parameter as the archive spells it, instead of
looking like an empty month. The parameter/standard check compares the same way, so
`parameter=PM10&standard=us_24h` is still rejected.

The API independently rejects a mismatched parameter/standard pair, unknown
standard, or invalid year/month with JSON and HTTP 400 before fetching day files.
Omitting `standard` still allows raw daily summaries without exceedance counts.
The offline tests include both PM2.5 and PM10 comparisons and leap-year dates.

## Archive row validation

The CSV parser skips malformed rows, non-finite measurements (`NaN` or infinity),
non-finite/out-of-range coordinates, non-positive location IDs, empty parameters
or units, and timestamps without a valid date and explicit timezone. UTC `Z`
is normalized to `+00:00`; other offsets and their local dates are preserved.
Finite negative measurements are retained as archived, not clipped to zero.

Rows sharing one timestamp (re-uploads or parallel sensors) are averaged per
timestamp, so each instant counts once in the daily mean and coverage; min and
max still reflect every archived value.

Daily statistics are grouped by units, so values in different units are never
averaged together. With a reference level selected, only series in that level's
unit (any spelling of µg/m³) are compared; the month API reports the number of
day-series left out as `n_days_other_units`.

A month view reads its day files concurrently (6 at a time) and returns them in
calendar order; it is all-or-nothing, so one failed file fails the month.

Archive requests are tried up to three times (0.5 s, then 1 s apart) on timeouts,
dropped connections, short reads and HTTP 429/5xx; 404 means no data and other
HTTP errors are not retried. A 429 or 503 that names `Retry-After` is honoured up to five
seconds instead, since the archive is saying when to come back; the HTTP-date form of the
header cannot be read as a number of seconds and falls back to the fixed backoff rather than
guessing.

A single archive response is read with a 24 MiB cap. Real bodies are far smaller - the
largest day file measured was 5,861 bytes gzip (location 5631, 11 parameters) - so a body
past the cap means the request did not return archive data at all. It is refused rather
than held in memory, answers the same JSON 502 as other unreadable-archive failures, and
is not retried, since the same body would come back.

If the archive cannot be read (network error, timeout, truncated or undecodable
file, or a listing whose XML or key layout is malformed), the API answers with a
JSON 502 and the UI shows the message; a corrupt listing is never read as 'no
records', an impossible listing key (e.g. month 99) is never silently dropped in
a way that would shorten a station's coverage window, and a month is
all-or-nothing, so no partial month is displayed.

One "Load month" reads about 30 archive day files. Repeat views of the same
station-month within 10 minutes are served from a small in-process cache (at most
32 station-months, oldest evicted first), so toggling the parameter or reference
level does not re-read the archive. Past months are effectively immutable; the
current month can lag newly archived files by up to those 10 minutes. Failures
are never cached - an archive error is retried against the archive, not replayed.

The station catalog is decoded once per file version. Parsing the catalog and its part
files takes about 4 ms for the shipped 1,573 stations, and `/api/stations` used to pay that
on every request, so each keystroke in the search box re-decoded the whole catalog. The
parsed list is now kept until a catalog file changes on disk (path, mtime and size of every
`data/catalog*.json`), so a re-harvest is picked up without a restart. A malformed catalog
is never cached as an answer: it answers 502 on every request until it is re-harvested.

A station's coverage (one listing request) is cached for the same 10 minutes as a month
read, at most 64 stations at once, so clicking the same station again does not re-list the
archive; a station that gained a month in the archive can lag that long. Failures are not
cached. Three coverage reads of the same station now make one archive request instead of
three.

Searching the station list matches the provider tag and the bare station name as well as the
display name and city, so `q=MPCB-3379567` finds Karve Road Pune, which no name or city match
ever would.

The station list pages. `/api/stations` takes `offset`, keeps a small page (60 stations when
browsing, 200 for a search), and always reports `count` (every match), `shown` (this page)
and `offset`, so a caller can reach the rest instead of the list ending at the page size. A
negative or non-numeric `offset` is a 400, not a silently empty page. The UI shows a "Load
more" button while matches remain.

Any month can be fetched as a file: `?format=csv` returns the same daily stats as a CSV
download (`aq-<location>-<year>-<month>-<parameter>.csv`, one row per day-series, the
numbers the page shows), with the same parameter/standard guard applied before any archive
read. Each row repeats the request's context - `station`, `location_id`, `standard`,
`n_rejected_rows`, `n_negative` - so a saved file still says what it is; the station name is
empty when the harvested catalog does not know that location, which is normal for a catalog
that is a sample.

Each day-series counts the readings below zero (`n_negative`), and the month reports
`n_days_negative`; the UI warns when it is non-zero. A negative concentration is
impossible for a mass measurement, but the readings stay in the archive view unclipped, so
the count makes them visible instead of leaving them to be spotted in a table. The seven
real day files I sampled across four stations while adding this held no negative reading,
so this is a guard, not a fix for an observed defect. The response lists the dates
(`negative_days`), the summary names up to five of them, and a day whose minimum is below
zero shows that minimum in amber in the table.

A day file belongs to one location, so a row carrying a different location_id is dropped
and counted as rejected rather than folded into this station's statistics. A malformed or
unreadable station catalog answers with a JSON 502 naming the catalog, instead of a bare
error page.

These checks prevent invalid records from poisoning daily means or coverage.
They do not certify sensor accuracy, correct units, or complete data. The month
API returns `n_rejected_rows` and the UI warns when it is non-zero. The count
covers every parameter in that month's files, not only the selected one.
A lower sample count can still reflect missing archive records as well as
rejected rows; missing files are not counted as rejected rows.

## How it works

```
openaq_explorer/
  s3archive.py   keyless S3 listings + day-file reads; coverage in 1 request/location
  aggregate.py   daily stats with cadence-aware coverage; stuck-sensor detection
  standards.py   reference 24h thresholds with named sources
  catalog.py     station metadata harvested from the archive itself
app.py           Flask JSON API + serves ui.html
ui.html          single-page UI (no build step, no JS dependencies)
tests/           unit tests over parsing, aggregation, flags, standards
```

Archive record layout: `records/csv.gz/locationid={id}/year={yyyy}/month={mm}/location-{id}-{yyyymmdd}.csv.gz`,
each a gzipped CSV of measurements with location name, coordinates, parameter, units and
timezone-aware timestamps. Daily stats group by each record's own local date, so a month
view holds only that month's local days; day-series whose local date falls outside it are
left out and counted in the response, since they belong to the neighbouring month.

How a day file is grouped depends on the provider. Most hold one whole local day (Karve
Road Pune's 2025-03-01 file contains only local 2025-03-01 rows at +05:30), but some carry
rows from two local dates (station 6140341 at -08:00 does). When a month's own files
contain a local date outside the month, the month's first and last local days are split
across files, so the two neighbouring day files are read as well and both edge days come
out complete. A neighbouring file the archive does not have shows up as lower coverage on
that edge day, never as a day that silently looks complete.

## Data attribution and honesty notes

- Source data: [OpenAQ](https://openaq.org) open-data archive (AWS Open Data). Original
  monitoring providers are preserved in each station record (e.g. `MPCB-3379567`).
- This is a historical archive viewer. It does not show live conditions and must not be
  used as a current-air-quality source.
- The reference thresholds are screening levels with named sources; nothing here is a
  regulatory or health determination.
- The catalog is a harvested sample with its harvest date; coverage windows reflect the
  archive at that time and are re-checked live when a station is opened.

## License

MIT - see [LICENSE](LICENSE).
