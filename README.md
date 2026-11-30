# Earthquake Data Pipeline

A small, local Python + DuckDB project for learning data engineering with public USGS earthquake data. It is designed to run on a personal computer without Docker, cloud accounts, API keys, or a background service.

## Milestone 1: offline foundation

The first milestone uses only the explicitly synthetic file `data/fixtures/synthetic_earthquakes.geojson`. It parses GeoJSON event fields and prints a preview; it does not contact USGS or write to DuckDB yet.

### Set up the isolated environment

Python 3.11 or newer is required. From this folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
```

The project pins DuckDB to `2.0.0` and pytest to `9.2.0` in `pyproject.toml`. DuckDB is in-process, so it does not require a running database service.

### Run the offline demo and tests

```bash
python -m earthquake_pipeline          # or: python -m earthquake_pipeline demo
pytest                                 # all tests are offline
```

## Milestone 2: extraction (live mode)

Fetch one **UTC calendar day** from the [USGS FDSN Event Web Service](https://earthquake.usgs.gov/fdsnws/event/1/) and save the response exactly as received:

```bash
python -m earthquake_pipeline extract --date 2026-11-20
```

Optional bounds: `--limit` (1–20000, default 20000), `--timeout` seconds (max 120, default 30), `--max-attempts` (1–5, default 3), `--raw-dir` (default `data/raw`).

What it does, in `src/earthquake_pipeline/extract.py`:

- **Bounded window:** `starttime=YYYY-MM-DDT00:00:00.000`, `endtime=YYYY-MM-DDT23:59:59.999` (FDSN's end time is inclusive, so stopping 1 ms early prevents double-counting an event at midnight). Future days are refused; the current UTC day is allowed but flagged as incomplete.
- **Timeouts and limited retries:** network errors, timeouts, HTTP 429 and 5xx are retried with 2 s, 4 s, … backoff. Other 4xx errors are not retried because the request itself is wrong.
- **Truncation check:** USGS stops at `limit` events. If the number received equals the limit, the run fails with `TruncationError` instead of silently losing events.
- **Raw preservation:** every response is saved byte-for-byte to `data/raw/<day>/usgs_<day>_retrieved_<timestamp>.geojson`, with a `.meta.json` file holding the source URL, requested start/end, retrieval time (UTC), HTTP status, attempts, event count, byte count, SHA-256 and outcome. Bad or truncated responses are saved too, with the problem recorded, then the run exits with status 1. Files are never overwritten; each run gets a new timestamp. `data/raw/` is git-ignored.
- **Logging:** request URL, retries, event count and elapsed time.

## Milestone 3: transformation (validate and quarantine)

```bash
python -m earthquake_pipeline transform --date 2026-11-20      # newest successful extraction of that day
python -m earthquake_pipeline transform --raw-file data/fixtures/synthetic_malformed.geojson
```

`src/earthquake_pipeline/transform.py` checks every record and writes two [JSON Lines](https://jsonlines.org/) files to `data/processed/<day>/` (or `data/processed/adhoc/` for `--raw-file`):

- `*.clean.jsonl`: one valid event per line.
- `*.quarantine.jsonl`: one rejected record per line, with **every** reason and the original record unchanged.

| Field | Rule | Unit / note |
|---|---|---|
| `id` | required, non-empty text | USGS event ID |
| `time`, `updated` | required numbers; `updated` ≥ `time`; `time` inside the requested day when extraction metadata exists | epoch **milliseconds** → aware UTC datetime |
| longitude, latitude | required; −180..180 and −90..90 | decimal degrees |
| depth | required; −10..1000 | **kilometers**; negative means above sea level and is valid |
| `mag` | `null`/absent → kept as `None` (*not reported*); non-number, NaN or outside −2..10 → quarantined (*invalid*) | magnitude has no unit; scale varies by `magType` |
| `place`, `type` | optional text | `type` is e.g. `earthquake`, `quarry blast`, `explosion` |

If the same ID appears more than once in one response, the revision with the newest `updated` wins, whatever order the records arrive in. Re-transforming a raw file replaces its outputs rather than adding copies. `data/processed/` is git-ignored.

## Milestone 4: loading and reporting (DuckDB + SQL)

```bash
python -m earthquake_pipeline load --date 2026-11-20          # every clean file for that day → data/warehouse/earthquakes.duckdb
python -m earthquake_pipeline report --date 2026-11-20        # one UTC day; omit --date for all loaded days

# Synthetic data goes to a separate database, so it never mixes with real events:
python -m earthquake_pipeline load --path data/processed/adhoc/synthetic_malformed.clean.jsonl   # → adhoc.duckdb
python -m earthquake_pipeline report --db data/warehouse/adhoc.duckdb
```

**Tables** (`src/earthquake_pipeline/load.py`):

| Table | Key | Holds |
|---|---|---|
| `events` | `event_id` | one row per event: its newest known revision |
| `quarantine` | (`source_file`, `feature_index`) | rejected records with reasons and original JSON |
| `load_runs` | – | one row per load: counts and elapsed time (an audit log) |

**Idempotent loading:** each clean file is staged in a temporary table and compared with `events`:

| Incoming vs stored `updated_at` | Action | Counted as |
|---|---|---|
| ID not stored yet | insert | `inserted` |
| newer | replace the stored row | `updated` |
| equal | keep stored row | `unchanged` |
| older | keep stored row | `stale_skipped` |

Each file loads in a single transaction, so a failure leaves the database exactly as it was. Every connection runs `SET TimeZone = 'UTC'`: `TIMESTAMPTZ` stores an instant, but the session time zone controls how it is displayed and how days are cut. Timestamps leave DuckDB as formatted text, which avoids an extra `pytz` dependency that DuckDB needs to return timezone-aware Python datetimes.

**Reports** (`src/earthquake_pipeline/report.py`), all computed in SQL:

- Counts and magnitude summary per `event_type`, plus an `ALL TYPES` total (`GROUP BY ROLLUP`). Missing magnitudes are counted separately and excluded from min/avg/median/max.
- The ten largest events by magnitude (ties broken by time, then ID).
- Quarantined record count.

Printed to the terminal and written to `reports/<database>/<day or all>/summary.csv` and `largest_events.csv`. `reports/` and `*.duckdb` are git-ignored.

## Learning journal

- **Decision:** begin with a local, synthetic GeoJSON response so parsing work and tests never depend on network availability.
- **Decision:** keep timestamps timezone-aware in UTC; treat USGS coordinate order as longitude, latitude, depth in kilometers.
- **Milestone 1 result:** the offline demo parsed 2 synthetic events; pytest ran 2 tests and both passed on Python 3.14.6 / macOS arm64.
- **2026-11-23 — Milestone 2 (learner chose to skip the Milestone 1 exercise).**
  - **Decision:** use the standard library `urllib` instead of `requests`, so no new dependency or pin is needed.
  - **Decision:** extraction does not clean data; it saves the raw bytes first, then validates, so even a bad response can be inspected later.
  - **Decision:** detect truncation by comparing the event count to the request limit. The real response has no `metadata.count` field when `limit` is set, so we can't rely on it.
  - **Decision:** tests inject a fake HTTP function and a fake `sleep`, so retry and failure tests run offline in milliseconds.
  - **Result:** 17 tests passed (15 new). Live run for 2026-11-20 returned HTTP 200 on 1 attempt in 0.64 s: 307 events, 223,855 bytes. The Milestone 1 parser read all 307; none had a missing magnitude; the largest was M 5.6 (`us6000uc4v`, southeast of the Loyalty Islands).
  - **Observed in real data:** 13 of the 307 events have negative depth (above sea level). These are valid USGS values, so Milestone 3 validation must not reject them.
- **2026-11-30 — Milestone 3 (learner skipped the Milestone 2 exercise).**
  - **Decision:** set the validation bounds after profiling the real 2026-11-20 file (magnitude −1.26..5.6, depth −2.11..622.356 km, some values whole numbers), so real events aren't rejected.
  - **Decision:** quarantine; never repair. Each rejected record keeps the original JSON and every reason, so one look shows everything wrong with it.
  - **Decision:** `True` and numeric strings like `"4.5"` are invalid magnitudes. Guessing a type would hide upstream bugs.
  - **Decision:** keep `type`, because the real data mixes earthquakes (297) with quarry blasts (5) and explosions (5). Reports can filter on it later.
  - **Decision:** within one file, the newest `updated` wins. Milestone 4 applies the same rule across runs in DuckDB.
  - **Result:** 50 tests passed (33 new). Synthetic malformed fixture: 8 in → 2 clean (1 with magnitude not reported), 4 quarantined with reasons, 2 duplicate revisions dropped. Real 2026-11-20 file: 307 in → 307 clean, 0 quarantined, 0 duplicates, window check on.
- **Milestone 3 review:** the learner answered both questions correctly. Silent coercion hides contract breaks; list position is not a fact about the record, `updated` is.
- **2026-11-30 — Milestone 4.**
  - **Decision:** stage, classify, then `UPDATE … WHERE newer` + `INSERT … WHERE NOT EXISTS`, rather than one opaque upsert, so every load reports inserted/updated/unchanged/stale counts.
  - **Decision:** on equal `updated_at`, keep the stored row (same tie rule as transform).
  - **Decision:** no `pytz`. DuckDB 2.0.0 requires it to return `TIMESTAMPTZ` values as Python datetimes, so SQL formats timestamps as text instead. Pin the session to UTC; a check showed the same stored instant printing as `18:07 -06` in a Chicago-time session.
  - **Decision:** synthetic files load into `adhoc.duckdb`, and reports go into per-database folders, so fake data can't contaminate or overwrite real results.
  - **Result:** 64 tests passed (14 new). Real 2026-11-20: first load 307 inserted; identical rerun 307 unchanged, table still 307.
  - **Real revisions:** re-extracting 2026-11-20 on 2026-11-30 returned 324 events, giving 17 inserted (added to the catalog late) and 3 updated. Replaying the 2026-11-23 file afterwards: 3 stale skipped, newer rows kept. The 3 revisions changed `updated` but not magnitude or place, so USGS revised fields we don't store.
  - **Real report (324 events):** 314 earthquakes, 5 explosions, 5 quarry blasts; magnitude min −1.26, mean 1.74, median 1.6, max 5.6 (`us6000uc4v`, southeast of the Loyalty Islands); 0 quarantined.
- **Milestone 4 review:** the learner answered both questions correctly. A failed load must roll back completely so reports never show half a batch and retries start from a known state, while the raw file remains the safety net. `avg(magnitude)` skips NULLs because "not reported" isn't zero, and reports should show reported and missing counts next to the average. (Caveat discussed: that only works if magnitudes are missing at random.)
- **Next:** Milestone 5, the end-to-end guide: one `run` command, failure and revision walkthroughs, architecture diagram, data dictionary, and the complete command reference.
