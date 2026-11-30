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
- **Next:** Milestone 3, transformation: validate IDs, timestamps and coordinates; quarantine malformed records with reasons; keep a missing magnitude separate from an invalid one.
