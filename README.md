# Earthquake Data Pipeline

A small, local data engineering project. It fetches one UTC day of earthquakes from the public [USGS FDSN Event Web Service](https://earthquake.usgs.gov/fdsnws/event/1/), preserves the original JSON, validates and cleans it, loads it into DuckDB, and produces SQL reports as terminal output and CSV.

It runs on a laptop (built on a Mac M3 with 8 GB RAM) with Python, DuckDB, SQL and pytest. There's no Docker, cloud account, API key, paid service or background process.

```
USGS API ─► extract ─► raw JSON + metadata ─► transform ─► clean / quarantine ─► load ─► DuckDB ─► report ─► terminal + CSV
```

- [Architecture and failure behavior](docs/architecture.md)
- [Data dictionary](docs/data_dictionary.md): every field, unit and file
- [Learning journal](docs/learning_journal.md): decisions and real results, milestone by milestone

## Setup

Requires Python 3.11 or newer (tested on 3.14.6). From this folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
```

Pinned in `pyproject.toml`: `duckdb==2.0.0` (in-process database, so nothing to start or stop) and `pytest==9.2.0`. The HTTP client is Python's standard `urllib`.

The commands below assume the environment is activated. Otherwise, replace `python` with `.venv/bin/python`.

## Commands

### Offline demo (no network)

```bash
python -m earthquake_pipeline demo
```

Runs `data/fixtures/synthetic_malformed.geojson` through transform → load → report. That file is **synthetic**: invented events, some deliberately broken. Output goes to a separate `data/warehouse/demo.duckdb` and `reports/demo/`, never mixed with real data. Expected: 8 records in → 2 clean, 4 quarantined (with reasons), 2 duplicate revisions dropped.

### Live mode: one UTC day, all stages

```bash
python -m earthquake_pipeline run --date 2026-11-21
```

| Option | Default | Bound |
|---|---|---|
| `--limit` | 20000 | 1–20000 (USGS maximum) |
| `--timeout` | 30 s | up to 120 s |
| `--max-attempts` | 3 | 1–5 |
| `--db` | `data/warehouse/earthquakes.duckdb` | |
| `--raw-dir`, `--processed-dir`, `--reports-dir` | `data/raw`, `data/processed`, `reports` | |

Running the same day again is safe. Unchanged events are left alone, and events USGS revised since your last run are updated.

### Individual stages

Useful for learning and debugging; `run` calls these same functions.

```bash
python -m earthquake_pipeline extract   --date 2026-11-21                    # → data/raw/2026-11-21/
python -m earthquake_pipeline transform --date 2026-11-21                    # newest successful extraction of that day
python -m earthquake_pipeline transform --raw-file data/fixtures/synthetic_malformed.geojson
python -m earthquake_pipeline load      --date 2026-11-21                    # every clean file of that day
python -m earthquake_pipeline load      --path data/processed/adhoc/synthetic_malformed.clean.jsonl   # → adhoc.duckdb
```

### Reports

```bash
python -m earthquake_pipeline report --date 2026-11-21                   # one UTC day
python -m earthquake_pipeline report                                     # all loaded days
python -m earthquake_pipeline report --db data/warehouse/demo.duckdb     # the demo database
```

Each report prints and writes `reports/<database>/<day or all>/summary.csv` (counts and magnitude summary per event type, plus an `ALL TYPES` row) and `largest_events.csv` (top 10 by magnitude).

### Tests

```bash
pytest
```

72 tests, all offline: parsing, missing and malformed data, duplicates, revisions, empty responses, API failures (timeouts, 5xx, 4xx, invalid JSON, truncation), idempotent loading, reports and full end-to-end runs with a fake USGS.

### Look inside the database

```bash
python -c "import duckdb; c=duckdb.connect('data/warehouse/earthquakes.duckdb', read_only=True); print(c.sql('SELECT event_type, count(*) FROM events GROUP BY ALL'))"
```

## Example: a real run

`python -m earthquake_pipeline run --date 2026-11-21` on 2026-11-30 (log lines trimmed, paths shortened):

```text
PIPELINE SUMMARY
  extract:   301 events, 1 attempt(s) → data/raw/2026-11-21/usgs_2026-11-21_retrieved_20261130T185153592654Z.geojson
  transform: 301 in → 301 clean, 0 quarantined, 0 duplicates dropped
  load:      301 in → inserted 301, updated 0, unchanged 0, stale skipped 0; quarantine 0 in → 0 new
  elapsed:   0.81s

event_type  events  magnitude_reported  magnitude_missing  min_magnitude  avg_magnitude  median_magnitude  max_magnitude
earthquake  301     301                 0                  -0.78          1.7            1.58              6.8
ALL TYPES   301     301                 0                  -0.78          1.7            1.58              6.8

rank  event_id    occurred_at_utc          magnitude  place
1     us6000ucij  2026-11-21 09:42:09 UTC  6.8        105 km NE of Lospalos, Timor Leste
2     us6000ucfm  2026-11-21 00:09:21 UTC  6.7        7 km ENE of Carhuamayo, Peru
3     us6000ucly  2026-11-21 10:45:33 UTC  5.9        238 km SW of Yanglong, China
...
```

Running it again immediately: `301 in → inserted 0, updated 0, unchanged 301`.

## How it handles problems

Real examples from this project's own runs. The full table is in [docs/architecture.md](docs/architecture.md#failure-behavior).

| Case | Command | Result |
|---|---|---|
| Possible truncation | `run --date 2026-11-22 --limit 50` | `TruncationError: Received 50 events, equal to the limit of 50`, exit 1. Raw file kept with `outcome: TruncationError`; nothing transformed or loaded. |
| Future day | `run --date 2026-12-25` | `2026-12-25 is in the future`, exit 1, no request made |
| Impossible date | `run --date 2026-02-30` | rejected by the argument parser, exit 2 |
| Malformed records | `demo` | 4 of 8 quarantined, e.g. `invalid magnitude 'big': expected a number`, `latitude 95.0 outside [-90.0, 90.0]` |
| USGS revisions | re-ran 2026-11-20 a week later | 324 events: 17 inserted (added late), 3 updated (newer `updated`), 304 unchanged |
| Old data replayed | loaded the week-old 2026-11-20 file again | 3 stale skipped; newer rows kept |
| API down / timeouts | covered by tests (`tests/test_extract.py`, `tests/test_pipeline.py`) | retried with backoff, then exit 1; database untouched |

## Key concepts

- **UTC everywhere.** USGS sends epoch milliseconds; they become timezone-aware UTC datetimes, DuckDB `TIMESTAMPTZ`, and every DuckDB session runs `SET TimeZone = 'UTC'`. A "day" always means a UTC calendar day.
- **Missing ≠ invalid.** A `null` magnitude means *not reported*: it's stored as NULL, counted in `magnitude_missing`, and excluded from averages. A magnitude like `"big"` is *invalid*, so the record is quarantined with the reason.
- **Raw first.** Every response is saved byte-for-byte with its URL, requested window, retrieval time and SHA-256 before any check runs.
- **Idempotent by event ID.** A newer `updated_at` replaces the stored row; an equal or older one never does. Each file loads in one transaction.

## Project layout

```
src/earthquake_pipeline/
  extract.py      1 · fetch one UTC day, retries, truncation check, raw + metadata
  transform.py    2 · validate, quarantine with reasons, in-file dedupe
  load.py         3 · DuckDB schema, idempotent load in one transaction
  report.py       4 · SQL summaries, ten largest, CSV
  pipeline.py     runs 1–4 in order, stops at first failure
  parser.py       Milestone 1 parser (kept for learning)
  __main__.py     command line
tests/            72 offline tests
data/fixtures/    synthetic test inputs (committed)
data/raw/  data/processed/  data/warehouse/  reports/   generated, git-ignored
docs/             architecture, data dictionary, learning journal
```

## Limitations

- One request covers one UTC day. Days with more than 20,000 events (rare) stop with `TruncationError` instead of being split automatically.
- Only the fields in the data dictionary are stored. A USGS revision that changes only other fields (for example `status`) still updates `updated_at` and `source_file`, but nothing else visible.
- Requesting the current UTC day works, but it's flagged `day_complete_at_retrieval: false` and will be missing later events until you run it again.
