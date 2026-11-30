# Architecture

The pipeline has four stages. Each one has its own module, reads the previous stage's output **from disk**, and can be run on its own. `pipeline.py` runs them in order and stops at the first failure.

```mermaid
flowchart LR
    USGS[("USGS FDSN<br/>Event Web Service")]
    FIX[/"data/fixtures/<br/>synthetic_*.geojson"/]

    subgraph E["1 · Extract — extract.py"]
        E1["one UTC day<br/>timeout · ≤5 attempts<br/>truncation check"]
    end
    RAW[/"data/raw/&lt;day&gt;/<br/>*.geojson + *.meta.json"/]

    subgraph T["2 · Transform — transform.py"]
        T1["validate each record<br/>dedupe by newest updated"]
    end
    CLEAN[/"data/processed/&lt;day&gt;/<br/>*.clean.jsonl"/]
    QUAR[/"*.quarantine.jsonl"/]

    subgraph L["3 · Load — load.py"]
        L1["stage → classify → one transaction<br/>newer updated_at wins"]
    end
    DB[("data/warehouse/<br/>earthquakes.duckdb<br/>events · quarantine · load_runs")]

    subgraph R["4 · Report — report.py"]
        R1["SQL: counts, magnitude<br/>summary, ten largest"]
    end
    OUT[/"terminal +<br/>reports/&lt;db&gt;/&lt;day&gt;/*.csv"/]

    USGS -->|HTTPS GET| E1 --> RAW --> T1
    FIX -. "demo / --raw-file" .-> T1
    T1 --> CLEAN --> L1
    T1 --> QUAR --> L1
    L1 --> DB --> R1 --> OUT
```

Plain-text version:

```
USGS API ──► extract ──► data/raw/<day>/*.geojson + .meta.json      (exact bytes + where/when)
                              │
fixtures ─(demo)─────────────►│
                              ▼
                          transform ──► data/processed/<day>/*.clean.jsonl
                                    └─► data/processed/<day>/*.quarantine.jsonl
                              ▼
                            load ──► data/warehouse/earthquakes.duckdb
                              ▼        (events, quarantine, load_runs)
                           report ──► terminal + reports/<db>/<day|all>/*.csv
```

## Why it's split this way

| Boundary | What it buys |
|---|---|
| Raw files on disk between extract and transform | You can re-run transform with new rules without calling USGS again, and every number traces back to an exact response (SHA-256 in the metadata). |
| JSON Lines between transform and load | Clean and rejected records are plain text you can open and inspect before anything touches the database. |
| One transaction per loaded file | A failed load leaves the database exactly as it was. |
| Reports only read the database | Reports can be re-run at any time and never change data. |

## Where each rule lives

| Rule | Module |
|---|---|
| Bounded window, timeouts, retries, truncation, raw preservation | `extract.py` |
| Required fields, ranges, missing vs invalid magnitude, in-file duplicates | `transform.py` |
| Idempotency, revision ordering across runs, quarantine storage, load log | `load.py` |
| Aggregations, ten largest, CSV | `report.py` |
| Order of stages, stop-on-failure | `pipeline.py` |
| Command-line arguments and printing | `__main__.py` |

## Failure behavior

| Situation | What happens | Exit code | Database |
|---|---|---|---|
| Network error, timeout, HTTP 429/5xx | Retried with 2 s, 4 s… backoff, up to `--max-attempts` | 1 if all attempts fail | untouched |
| Other HTTP 4xx | Not retried (the request itself is wrong) | 1 | untouched |
| Response is not JSON / not a FeatureCollection | Raw saved with `outcome` recorded, run stops | 1 | untouched |
| Events received = `--limit` (possible truncation) | Raw saved with `outcome: TruncationError`, run stops | 1 | untouched |
| Future date / out-of-range option | Refused before any request | 1 | untouched |
| Impossible date (`2026-02-30`) | Rejected by the argument parser | 2 | untouched |
| Malformed record | Quarantined with reasons; the rest of the day loads | 0 | clean rows + quarantine |
| Empty day (HTTP 204 or zero features) | Runs normally, report says no events | 0 | no new rows |
| Same day run again | Every row `unchanged` | 0 | unchanged |
| USGS revised an event | Newer `updated_at` replaces the stored row | 0 | row updated |
| An older file replayed | Rows counted as `stale_skipped` | 0 | unchanged |
