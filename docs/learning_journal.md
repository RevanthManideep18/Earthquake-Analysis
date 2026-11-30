# Learning journal

Decisions, results and next steps, milestone by milestone. All results below are from real runs on Python 3.14.6 / macOS arm64 (Mac M3, 8 GB RAM).

## Milestone 1: offline foundation (2026-11-16)

- **Decision:** begin with a local, synthetic GeoJSON response so parsing work and tests never depend on network availability.
- **Decision:** keep timestamps timezone-aware in UTC; treat USGS coordinate order as longitude, latitude, depth in kilometers.
- **Decision:** pin DuckDB 2.0.0 and pytest 9.2.0 after checking their official documentation.
- **Result:** the offline demo parsed 2 synthetic events; pytest ran 2 tests and both passed.

## Milestone 2: extraction (2026-11-23)

The learner chose to skip the Milestone 1 exercise.

- **Decision:** use the standard library `urllib` instead of `requests`, so no new dependency or pin is needed.
- **Decision:** extraction does not clean data; it saves the raw bytes first, then validates, so even a bad response can be inspected later.
- **Decision:** detect truncation by comparing the event count to the request limit. The real response has no `metadata.count` field when `limit` is set, so we can't rely on it.
- **Decision:** tests inject a fake HTTP function and a fake `sleep`, so retry and failure tests run offline in milliseconds.
- **Result:** 17 tests passed (15 new). Live run for 2026-11-20 returned HTTP 200 on 1 attempt in 0.64 s: 307 events, 223,855 bytes. The Milestone 1 parser read all 307; none had a missing magnitude; the largest was M 5.6 (`us6000uc4v`, southeast of the Loyalty Islands).
- **Observed in real data:** 13 of the 307 events have negative depth (above sea level). These are valid USGS values, so Milestone 3 validation must not reject them.

## Milestone 3: transformation (2026-11-30)

The learner skipped the Milestone 2 exercise.

- **Decision:** set the validation bounds after profiling the real 2026-11-20 file (magnitude −1.26..5.6, depth −2.11..622.356 km, some values whole numbers), so real events aren't rejected.
- **Decision:** quarantine; never repair. Each rejected record keeps the original JSON and every reason, so one look shows everything wrong with it.
- **Decision:** `True` and numeric strings like `"4.5"` are invalid magnitudes. Guessing a type would hide upstream bugs.
- **Decision:** keep `type`, because the real data mixes earthquakes (297) with quarry blasts (5) and explosions (5).
- **Decision:** within one file, the newest `updated` wins.
- **Result:** 50 tests passed (33 new). Synthetic malformed fixture: 8 in → 2 clean (1 with magnitude not reported), 4 quarantined with reasons, 2 duplicate revisions dropped. Real 2026-11-20 file: 307 in → 307 clean, 0 quarantined, 0 duplicates, window check on.
- **Review:** the learner answered both questions correctly. Silent coercion hides contract breaks; list position is not a fact about the record, `updated` is.

## Milestone 4: loading and reporting (2026-11-30)

- **Decision:** stage, classify, then `UPDATE … WHERE newer` + `INSERT … WHERE NOT EXISTS`, rather than one opaque upsert, so every load reports inserted/updated/unchanged/stale counts.
- **Decision:** on equal `updated_at`, keep the stored row (same tie rule as transform).
- **Decision:** no `pytz`. DuckDB 2.0.0 requires it to return `TIMESTAMPTZ` values as Python datetimes, so SQL formats timestamps as text instead. Pin the session to UTC; a check showed the same stored instant printing as `18:07 -06` in a Chicago-time session.
- **Decision:** synthetic files load into separate databases, and reports go into per-database folders, so fake data can't contaminate or overwrite real results.
- **Result:** 64 tests passed (14 new). Real 2026-11-20: first load 307 inserted; identical rerun 307 unchanged, table still 307.
- **Real revisions:** re-extracting 2026-11-20 on 2026-11-30 returned 324 events, giving 17 inserted (added to the catalog late) and 3 updated. Replaying the 2026-11-23 file afterwards: 3 stale skipped, newer rows kept. The 3 revisions changed `updated` but not magnitude or place, so USGS revised fields we don't store.
- **Real report (324 events):** 314 earthquakes, 5 explosions, 5 quarry blasts; magnitude min −1.26, mean 1.74, median 1.6, max 5.6; 0 quarantined.
- **Review:** the learner answered both questions correctly. A failed load must roll back completely so reports never show half a batch and retries start from a known state, while the raw file remains the safety net. `avg(magnitude)` skips NULLs because "not reported" isn't zero, and reports should show reported and missing counts next to the average. (Caveat discussed: that only works if magnitudes are missing at random.)

## Milestone 5: end-to-end guide (2026-11-30)

- **Decision:** `pipeline.py` only orders the stages and stops at the first failure; every rule stays in its stage's module.
- **Decision:** `demo` now runs the full offline pipeline (transform → load → report) on the malformed synthetic fixture into `demo.duckdb`, so the quarantine path is visible without a network.
- **Decision:** the learning journal moved from the README to this file, so the README can be a usage guide.
- **Observed:** DuckDB 2.0.0 removed `fetchone()` on relations returned by `con.sql(...)`. The pipeline uses `con.execute(...).fetchone()`, which still works.
- **Result:** 72 tests passed (8 new end-to-end tests with a fake USGS). A fresh virtual environment installed from the README instructions resolved duckdb 2.0.0 and pytest 9.2.0 and also passed 72.
- **Real live run, 2026-11-21:** 301 events extracted on 1 attempt, 301 clean, 301 inserted, 0.81 s end to end. Largest: M 6.8 (`us6000ucij`, 105 km NE of Lospalos, Timor Leste), then M 6.7 (`us6000ucfm`, near Carhuamayo, Peru). Rerun: 301 unchanged.
- **Real failure checks:** `run --date 2026-11-22 --limit 50` → `TruncationError`, exit 1, raw file kept with `outcome: TruncationError`, no processed files, database still 625 events. Future date → exit 1. `2026-02-30` → exit 2 (argument parser).

- **Review:** the learner answered both questions correctly.
  - The orchestrator coordinates order and timing while each stage owns its rules (validation in transform; writes and revision handling in load), which keeps rules easy to find, test and reuse without the full pipeline.
  - To make status-only revisions useful: add USGS `status` to the clean record and table, let a newer `updated` replace the row, and keep deleted events as inactive rows. The cost grows with history: latest status only means a column, validation and tests; full history means more storage, revision logic and reports that separate current from past values.
  - Points added in discussion: the loader already replaces the whole row on a newer `updated_at`, so it needs no change. USGS omits deleted events unless the request includes `includedeleted=true`. An event missing from a later response must not be treated as deleted; only an explicit `status: deleted` proves it. Full history fits an append-only `event_revisions` table plus an `events_current` view (SCD Type 2).
- **Status:** all five milestones complete; all review questions answered. The hands-on exercises were skipped by choice.

## Possible next steps (beyond the brief)

- Store USGS `status` and request `includedeleted=true`, so reviews and deletions become visible (see the Milestone 5 review above).

- Backfill a date range by looping `run` over days (keeps each request bounded to one day).
- Store more USGS fields (`magType`, `status`, `felt`, `tsunami`) so revisions that only change those become visible.
- Compare `largest_events.csv` across days to spot aftershock sequences.
