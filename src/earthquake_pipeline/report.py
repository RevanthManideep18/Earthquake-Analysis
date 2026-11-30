"""SQL reports over the DuckDB ``events`` table: terminal output and CSV files.

All numbers come from SQL. Python only formats and writes them.
"""

from __future__ import annotations

import csv
import logging
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb

logger = logging.getLogger(__name__)

# Magnitude statistics ignore NULLs (not reported). That is what SQL's
# aggregate functions do by default, and it is exactly what we want:
# "not reported" is not zero.
SUMMARY_SQL = """
SELECT
    CASE WHEN grouping(event_type) = 1 THEN 'ALL TYPES'
         ELSE coalesce(event_type, '(unknown)') END   AS event_type,
    count(*)                                          AS events,
    count(magnitude)                                  AS magnitude_reported,
    count(*) - count(magnitude)                       AS magnitude_missing,
    round(min(magnitude), 2)                          AS min_magnitude,
    round(avg(magnitude), 2)                          AS avg_magnitude,
    round(median(magnitude), 2)                       AS median_magnitude,
    round(max(magnitude), 2)                          AS max_magnitude,
    grouping(event_type)                              AS is_total
FROM events
WHERE occurred_at >= ? AND occurred_at < ?
GROUP BY ROLLUP (event_type)
ORDER BY is_total, events DESC, event_type
"""

LARGEST_SQL = """
SELECT
    row_number() OVER (ORDER BY magnitude DESC, occurred_at, event_id) AS rank,
    event_id,
    strftime(occurred_at, '%Y-%m-%d %H:%M:%S') || ' UTC'               AS occurred_at_utc,
    magnitude,
    event_type,
    place,
    latitude,
    longitude,
    depth_km
FROM events
WHERE occurred_at >= ? AND occurred_at < ? AND magnitude IS NOT NULL
ORDER BY rank
LIMIT 10
"""

QUARANTINE_SQL = "SELECT count(*) FROM quarantine WHERE source_file LIKE ?"

# A window wide enough to mean "everything" without special-casing the SQL.
ALL_TIME = (datetime(1, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC))


@dataclass(frozen=True)
class Table:
    columns: list[str]
    rows: list[tuple]


@dataclass(frozen=True)
class Report:
    label: str
    summary: Table
    largest: Table
    quarantined: int


def _query(con: duckdb.DuckDBPyConnection, sql: str, params: list) -> Table:
    cursor = con.execute(sql, params)
    return Table([d[0] for d in cursor.description], cursor.fetchall())


def build_report(con: duckdb.DuckDBPyConnection, day: date | None = None) -> Report:
    if day is None:
        window, label, source_pattern = ALL_TIME, "all", "%"
    else:
        start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        window = (start, start + timedelta(days=1))
        label = day.isoformat()
        # Quarantined records may have broken timestamps, so we attribute them
        # to a day by the raw file they came from (usgs_<day>_retrieved_...).
        source_pattern = f"usgs_{label}_%"

    summary = _query(con, SUMMARY_SQL, list(window))
    # Drop the helper is_total column. On an empty table ROLLUP still returns a
    # grand-total row with 0 events; treat that as "no rows" for the report.
    summary = Table(
        summary.columns[:-1], [row[:-1] for row in summary.rows if row[1] > 0]
    )
    largest = _query(con, LARGEST_SQL, list(window))
    [quarantined] = con.execute(QUARANTINE_SQL, [source_pattern]).fetchone()
    return Report(label, summary, largest, quarantined)


def _format_table(table: Table) -> str:
    cells = [[("" if v is None else str(v)) for v in row] for row in table.rows]
    widths = [
        max([len(c)] + [len(row[i]) for row in cells]) for i, c in enumerate(table.columns)
    ]
    lines = ["  ".join(c.ljust(w) for c, w in zip(table.columns, widths))]
    lines.append("  ".join("-" * w for w in widths))
    lines += ["  ".join(v.ljust(w) for v, w in zip(row, widths)) for row in cells]
    return "\n".join(lines)


def format_report(report: Report) -> str:
    title = "all loaded days" if report.label == "all" else f"UTC day {report.label}"
    parts = [f"EARTHQUAKE REPORT — {title}", ""]
    if not report.summary.rows:
        parts.append("No events loaded for this period.")
    else:
        parts += ["Counts and magnitude summary (missing magnitudes excluded from stats)",
                  _format_table(report.summary), "",
                  "Ten largest events by magnitude", _format_table(report.largest)]
    parts += ["", f"Quarantined records: {report.quarantined}"]
    return "\n".join(parts)


def write_csvs(report: Report, reports_dir: Path) -> list[Path]:
    out_dir = reports_dir / report.label
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, table in (("summary.csv", report.summary), ("largest_events.csv", report.largest)):
        path = out_dir / name
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(table.columns)
            writer.writerows(table.rows)
        written.append(path)
    return written


def run_report(
    con: duckdb.DuckDBPyConnection, reports_dir: Path, day: date | None = None
) -> tuple[Report, list[Path]]:
    started = time.perf_counter()
    report = build_report(con, day)
    paths = write_csvs(report, reports_dir)
    logger.info(
        "Report %s: %d summary rows, %d largest events, %d quarantined; %.2fs",
        report.label, len(report.summary.rows), len(report.largest.rows),
        report.quarantined, time.perf_counter() - started,
    )
    return report, paths
