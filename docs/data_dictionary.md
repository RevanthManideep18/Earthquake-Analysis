# Data dictionary

All times are **UTC**. Source: [USGS FDSN Event Web Service](https://earthquake.usgs.gov/fdsnws/event/1/) GeoJSON (`format=geojson`).

## Source → stored field mapping

| USGS GeoJSON | Stored as | Type | Unit / meaning | Missing / invalid handling |
|---|---|---|---|---|
| `id` | `event_id` | text | USGS event ID, stable across revisions | required; missing/empty → quarantine |
| `properties.time` | `occurred_at` | timestamp (UTC) | epoch **milliseconds** in source | required; non-number or out of range → quarantine; must fall inside the requested day |
| `properties.updated` | `updated_at` | timestamp (UTC) | when USGS last revised the event; epoch ms in source | required; earlier than `time` → quarantine |
| `properties.mag` | `magnitude` | number or NULL | dimensionless; the scale varies by `properties.magType` (ml, md, mb, mww…) | `null`/absent → stored as NULL (*not reported*, valid); non-number, NaN, `true`, `"4.5"` or outside −2..10 → quarantine (*invalid*) |
| `properties.place` | `place` | text or NULL | human-readable location | optional; non-text → quarantine |
| `properties.type` | `event_type` | text or NULL | `earthquake`, `quarry blast`, `explosion`, … | optional; non-text → quarantine |
| `geometry.coordinates[0]` | `longitude` | number | decimal degrees, −180..180 | required |
| `geometry.coordinates[1]` | `latitude` | number | decimal degrees, −90..90 | required |
| `geometry.coordinates[2]` | `depth_km` | number | **kilometers** below sea level, −10..1000; negative = above sea level (valid) | required |

GeoJSON coordinate order is **longitude, latitude, depth**, the reverse of the usual "lat, lon" spoken order.

## DuckDB tables (`data/warehouse/earthquakes.duckdb`)

### `events`: one row per event, newest known revision

| Column | Type | Notes |
|---|---|---|
| `event_id` | VARCHAR, **primary key** | |
| `occurred_at` | TIMESTAMPTZ | |
| `updated_at` | TIMESTAMPTZ | decides which revision wins |
| `magnitude` | DOUBLE, nullable | NULL = not reported |
| `place` | VARCHAR, nullable | |
| `event_type` | VARCHAR, nullable | |
| `longitude`, `latitude` | DOUBLE | decimal degrees |
| `depth_km` | DOUBLE | kilometers |
| `source_file` | VARCHAR | raw file the stored revision came from |
| `loaded_at` | TIMESTAMPTZ | when this revision was written |

### `quarantine`: rejected records

| Column | Type | Notes |
|---|---|---|
| `source_file` | VARCHAR | part of the primary key |
| `feature_index` | INTEGER | position in the raw file; part of the primary key |
| `event_id` | VARCHAR, nullable | NULL when the ID itself was the problem |
| `reasons` | VARCHAR[] | every rule the record broke |
| `raw_feature` | JSON | the original record, unchanged |
| `loaded_at` | TIMESTAMPTZ | |

### `load_runs`: audit log, one row per loaded file

`loaded_at`, `clean_file`, `rows_in`, `inserted`, `updated`, `unchanged`, `stale_skipped`, `quarantine_rows_in`, `quarantine_inserted`, `elapsed_seconds`.

## Files on disk

### `data/raw/<day>/usgs_<day>_retrieved_<UTC timestamp>.geojson`

The response body exactly as received (empty for HTTP 204). Never modified or overwritten.

### `…/<same name>.meta.json`

| Field | Meaning |
|---|---|
| `source_url` | the exact request URL |
| `requested_start_utc` | start of the requested day (inclusive) |
| `requested_end_utc_exclusive` | start of the next day (exclusive) |
| `day_complete_at_retrieval` | `false` if the day hadn't finished in UTC yet |
| `retrieved_at_utc` | when the response arrived |
| `http_status`, `attempts`, `limit` | request details |
| `feature_count`, `byte_count`, `sha256` | what was received; the hash proves the raw file is unchanged |
| `outcome`, `problem` | `ok`, or the error class and message |
| `raw_file` | name of the matching `.geojson` |

### `data/processed/<day>/*.clean.jsonl` and `*.quarantine.jsonl`

One JSON object per line. Clean lines use the `events` column names (timestamps as ISO 8601 text, without `loaded_at`). Quarantine lines have `source_file`, `feature_index`, `event_id`, `reasons`, `raw_feature`.

### `reports/<database>/<day or all>/summary.csv`

`event_type` (plus an `ALL TYPES` total row), `events`, `magnitude_reported`, `magnitude_missing`, `min_magnitude`, `avg_magnitude`, `median_magnitude`, `max_magnitude`. Magnitude statistics exclude NULLs and are rounded to 2 decimals.

### `reports/<database>/<day or all>/largest_events.csv`

`rank`, `event_id`, `occurred_at_utc`, `magnitude`, `event_type`, `place`, `latitude`, `longitude`, `depth_km`. Top 10 by magnitude; ties broken by time, then ID; events without a magnitude are excluded.
