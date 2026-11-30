"""Load clean and quarantined records into DuckDB, idempotently.

Idempotent means running the same load twice leaves the database exactly as
running it once. We get that from two rules:

- ``events`` is keyed on ``event_id``. An incoming row is inserted if the ID
  is new, replaces the stored row only if its ``updated_at`` is *newer*, and
  is ignored otherwise (same revision, or an older one arriving late).
- ``quarantine`` is keyed on (``source_file``, ``feature_index``), so the same
  rejected record is stored once no matter how often it is loaded.

Each file loads in one transaction: either all of it lands or none of it does.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id     VARCHAR PRIMARY KEY,
    occurred_at  TIMESTAMPTZ NOT NULL,   -- stored as an instant; shown in UTC
    updated_at   TIMESTAMPTZ NOT NULL,   -- USGS revision time; newer wins
    magnitude    DOUBLE,                 -- NULL = not reported by USGS
    place        VARCHAR,
    event_type   VARCHAR,                -- earthquake, quarry blast, explosion, ...
    longitude    DOUBLE NOT NULL,        -- decimal degrees, -180..180
    latitude     DOUBLE NOT NULL,        -- decimal degrees, -90..90
    depth_km     DOUBLE NOT NULL,        -- kilometers; negative = above sea level
    source_file  VARCHAR NOT NULL,       -- raw file this revision came from
    loaded_at    TIMESTAMPTZ NOT NULL    -- when this revision was written here
);
CREATE TABLE IF NOT EXISTS quarantine (
    source_file    VARCHAR NOT NULL,
    feature_index  INTEGER NOT NULL,
    event_id       VARCHAR,
    reasons        VARCHAR[] NOT NULL,
    raw_feature    JSON,
    loaded_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (source_file, feature_index)
);
CREATE TABLE IF NOT EXISTS load_runs (
    loaded_at            TIMESTAMPTZ NOT NULL,
    clean_file           VARCHAR NOT NULL,
    rows_in              INTEGER NOT NULL,
    inserted             INTEGER NOT NULL,
    updated              INTEGER NOT NULL,
    unchanged            INTEGER NOT NULL,
    stale_skipped        INTEGER NOT NULL,
    quarantine_rows_in   INTEGER NOT NULL,
    quarantine_inserted  INTEGER NOT NULL,
    elapsed_seconds      DOUBLE NOT NULL
);
"""

EVENT_COLUMNS = (
    "event_id", "occurred_at", "updated_at", "magnitude", "place", "event_type",
    "longitude", "latitude", "depth_km", "source_file",
)


@dataclass(frozen=True)
class LoadResult:
    clean_file: str
    rows_in: int
    inserted: int
    updated: int
    unchanged: int
    stale_skipped: int
    quarantine_rows_in: int
    quarantine_inserted: int
    elapsed_seconds: float


def connect(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open (or create) the database, pin the session to UTC, ensure tables."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path))
    # TIMESTAMPTZ stores an instant; the session time zone only controls how
    # it is displayed and how dates are cut. Pin it so results never depend
    # on the laptop's local time zone.
    con.execute("SET TimeZone = 'UTC'")
    con.execute(SCHEMA)
    return con


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def quarantine_path_for(clean_path: Path) -> Path:
    return clean_path.with_name(clean_path.name.replace(".clean.jsonl", ".quarantine.jsonl"))


def load_clean_file(
    con: duckdb.DuckDBPyConnection,
    clean_path: Path,
    now: datetime | None = None,
) -> LoadResult:
    """Load one transform output (and its quarantine sibling) in one transaction."""
    started = time.perf_counter()
    loaded_at = now or datetime.now(UTC)
    rows = _read_jsonl(clean_path)
    quarantine_rows = _read_jsonl(quarantine_path_for(clean_path))

    event_tuples = [
        (
            r["event_id"],
            datetime.fromisoformat(r["occurred_at"]),
            datetime.fromisoformat(r["updated_at"]),
            r["magnitude"], r["place"], r["event_type"],
            r["longitude"], r["latitude"], r["depth_km"], r["source_file"],
        )
        for r in rows
    ]
    columns = ", ".join(EVENT_COLUMNS)
    placeholders = ", ".join("?" for _ in EVENT_COLUMNS)

    con.begin()
    try:
        # 1. Stage the incoming rows in a temporary table shaped like events.
        con.execute(
            f"CREATE OR REPLACE TEMP TABLE staging AS SELECT {columns} FROM events LIMIT 0"
        )
        if event_tuples:
            con.executemany(f"INSERT INTO staging VALUES ({placeholders})", event_tuples)
        [dupes] = con.execute(
            "SELECT count(*) - count(DISTINCT event_id) FROM staging"
        ).fetchone()
        if dupes:
            raise ValueError(f"{clean_path.name} repeats {dupes} event id(s); re-run transform")

        # 2. Classify each staged row against what is already stored.
        inserted, updated, unchanged, stale = con.execute(
            """
            SELECT
                count(*) FILTER (WHERE e.event_id IS NULL),
                count(*) FILTER (WHERE s.updated_at >  e.updated_at),
                count(*) FILTER (WHERE s.updated_at =  e.updated_at),
                count(*) FILTER (WHERE s.updated_at <  e.updated_at)
            FROM staging s LEFT JOIN events e ON e.event_id = s.event_id
            """
        ).fetchone()

        # 3. Newer revisions replace stored rows; older/equal ones do nothing.
        assignments = ", ".join(f"{c} = s.{c}" for c in EVENT_COLUMNS if c != "event_id")
        con.execute(
            f"""
            UPDATE events SET {assignments}, loaded_at = ?
            FROM staging s
            WHERE events.event_id = s.event_id AND s.updated_at > events.updated_at
            """,
            [loaded_at],
        )
        # 4. Brand-new IDs are inserted.
        con.execute(
            f"""
            INSERT INTO events ({columns}, loaded_at)
            SELECT {columns}, ? FROM staging s
            WHERE NOT EXISTS (SELECT 1 FROM events e WHERE e.event_id = s.event_id)
            """,
            [loaded_at],
        )

        # 5. Quarantine: store each rejected record once.
        [before] = con.execute("SELECT count(*) FROM quarantine").fetchone()
        if quarantine_rows:
            con.executemany(
                """
                INSERT INTO quarantine VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                [
                    (
                        q["source_file"], q["feature_index"], q["event_id"],
                        q["reasons"], json.dumps(q["raw_feature"]), loaded_at,
                    )
                    for q in quarantine_rows
                ],
            )
        [after] = con.execute("SELECT count(*) FROM quarantine").fetchone()

        result = LoadResult(
            clean_file=clean_path.name,
            rows_in=len(rows),
            inserted=inserted,
            updated=updated,
            unchanged=unchanged,
            stale_skipped=stale,
            quarantine_rows_in=len(quarantine_rows),
            quarantine_inserted=after - before,
            elapsed_seconds=time.perf_counter() - started,
        )
        con.execute(
            "INSERT INTO load_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                loaded_at, result.clean_file, result.rows_in, result.inserted,
                result.updated, result.unchanged, result.stale_skipped,
                result.quarantine_rows_in, result.quarantine_inserted,
                result.elapsed_seconds,
            ],
        )
        con.commit()
    except Exception:
        con.rollback()
        raise

    logger.info(
        "Loaded %s: %d in → %d inserted, %d updated, %d unchanged, %d stale skipped; "
        "quarantine %d in → %d new; %.2fs",
        result.clean_file, result.rows_in, result.inserted, result.updated,
        result.unchanged, result.stale_skipped, result.quarantine_rows_in,
        result.quarantine_inserted, result.elapsed_seconds,
    )
    return result


def clean_files_for_day(processed_dir: Path, day_label: str) -> list[Path]:
    files = sorted((processed_dir / day_label).glob("*.clean.jsonl"))
    if not files:
        raise FileNotFoundError(
            f"No clean files in {processed_dir / day_label}; run `transform --date {day_label}` first"
        )
    return files
