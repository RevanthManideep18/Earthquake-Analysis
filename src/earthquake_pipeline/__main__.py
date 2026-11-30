"""Command-line entry point.

    python -m earthquake_pipeline demo                  # offline: synthetic data, full pipeline
    python -m earthquake_pipeline run --date YYYY-MM-DD # live: one UTC day, full pipeline

Individual stages (useful for learning and debugging):

    python -m earthquake_pipeline extract   --date YYYY-MM-DD
    python -m earthquake_pipeline transform --date YYYY-MM-DD | --raw-file PATH
    python -m earthquake_pipeline load      --date YYYY-MM-DD | --path FILE.clean.jsonl
    python -m earthquake_pipeline report    [--date YYYY-MM-DD] [--db PATH]
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import date
from pathlib import Path

from earthquake_pipeline.extract import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_TIMEOUT_SECONDS,
    USGS_MAX_LIMIT,
    ExtractionError,
    extract_day,
)
from earthquake_pipeline.load import LoadResult, clean_files_for_day, connect, load_clean_file
from earthquake_pipeline.pipeline import Paths, RunSummary, run_day, run_fixture
from earthquake_pipeline.report import format_report, run_report
from earthquake_pipeline.transform import (
    latest_ok_raw_file,
    read_raw,
    transform_payload,
    write_outputs,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEMO_FIXTURE = PROJECT_ROOT / "data" / "fixtures" / "synthetic_malformed.geojson"
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
WAREHOUSE = PROJECT_ROOT / "data" / "warehouse"
DEFAULT_DB = WAREHOUSE / "earthquakes.duckdb"
# Synthetic data always goes to separate databases so it never mixes with real data.
DEMO_DB = WAREHOUSE / "demo.duckdb"
ADHOC_DB = WAREHOUSE / "adhoc.duckdb"
DEFAULT_REPORTS_DIR = PROJECT_ROOT / "reports"

logger = logging.getLogger("earthquake_pipeline")


def _add_extract_bounds(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--date", required=True, type=date.fromisoformat,
        help="UTC calendar day, e.g. 2026-11-20",
    )
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--limit", type=int, default=USGS_MAX_LIMIT, help="1..20000")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="seconds, max 120")
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS, help="1..5")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m earthquake_pipeline")
    commands = parser.add_subparsers(dest="command")

    commands.add_parser("demo", help="offline: synthetic data through transform, load and report")

    run = commands.add_parser("run", help="live: extract, transform, load and report one UTC day")
    _add_extract_bounds(run)
    run.add_argument("--processed-dir", type=Path, default=DEFAULT_PROCESSED_DIR)
    run.add_argument("--db", type=Path, default=DEFAULT_DB)
    run.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS_DIR)

    extract = commands.add_parser(
        "extract", help="fetch one UTC day from USGS and save the raw response"
    )
    _add_extract_bounds(extract)

    transform = commands.add_parser(
        "transform", help="validate a raw response into clean and quarantine files"
    )
    source = transform.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--date", type=date.fromisoformat,
        help="use the newest successful extraction for this UTC day",
    )
    source.add_argument("--raw-file", type=Path, help="transform one specific raw file")
    transform.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    transform.add_argument("--processed-dir", type=Path, default=DEFAULT_PROCESSED_DIR)

    load = commands.add_parser("load", help="load clean + quarantine files into DuckDB")
    load_source = load.add_mutually_exclusive_group(required=True)
    load_source.add_argument(
        "--date", type=date.fromisoformat, help="load every clean file for this UTC day"
    )
    load_source.add_argument(
        "--path", type=Path, help="load one *.clean.jsonl file (default db: adhoc.duckdb)"
    )
    load.add_argument("--processed-dir", type=Path, default=DEFAULT_PROCESSED_DIR)
    load.add_argument("--db", type=Path, help=f"default: {DEFAULT_DB.name} for --date")

    report = commands.add_parser("report", help="print SQL reports and write CSV files")
    report.add_argument(
        "--date", type=date.fromisoformat, help="limit to one UTC day (default: all days)"
    )
    report.add_argument("--db", type=Path, default=DEFAULT_DB)
    report.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    return parser


def _load_line(r: LoadResult) -> str:
    return (
        f"{r.rows_in} in → inserted {r.inserted}, updated {r.updated}, "
        f"unchanged {r.unchanged}, stale skipped {r.stale_skipped}; "
        f"quarantine {r.quarantine_rows_in} in → {r.quarantine_inserted} new"
    )


def _print_summary(summary: RunSummary, db_path: Path) -> None:
    t = summary.transform
    print("PIPELINE SUMMARY")
    if summary.extraction:
        e = summary.extraction
        print(f"  extract:   {e.feature_count} events, {e.attempts} attempt(s) → {e.raw_path}")
    else:
        print(f"  source:    {summary.source_file} (SYNTHETIC — no USGS request was made)")
    print(
        f"  transform: {t.input_count} in → {len(t.events)} clean, "
        f"{len(t.quarantined)} quarantined, {t.duplicates_dropped} duplicates dropped"
    )
    for record in t.quarantined:
        print(f"             quarantined #{record.feature_index} "
              f"{record.event_id or '<no id>'}: " + "; ".join(record.reasons))
    print(f"  load:      {_load_line(summary.load)} → {db_path}")
    print(f"  elapsed:   {summary.elapsed_seconds:.2f}s")
    print()
    print(format_report(summary.report))
    print()
    for path in summary.csv_paths:
        print(f"CSV written: {path}")


def run_demo_command(_: argparse.Namespace) -> int:
    print("SYNTHETIC TRAINING DATA ONLY — no USGS API request is made\n")
    paths = Paths(DEFAULT_RAW_DIR, DEFAULT_PROCESSED_DIR, DEMO_DB, DEFAULT_REPORTS_DIR)
    _print_summary(run_fixture(DEMO_FIXTURE, paths), DEMO_DB)
    return 0


def run_pipeline_command(args: argparse.Namespace) -> int:
    paths = Paths(args.raw_dir, args.processed_dir, args.db, args.reports_dir)
    try:
        summary = run_day(
            args.date, paths,
            limit=args.limit, timeout=args.timeout, max_attempts=args.max_attempts,
        )
    except (ExtractionError, ValueError) as error:
        logger.error("Pipeline stopped before loading anything: %s", error)
        return 1
    _print_summary(summary, args.db)
    return 0


def run_extract(args: argparse.Namespace) -> int:
    try:
        result = extract_day(
            args.date, args.raw_dir,
            limit=args.limit, timeout=args.timeout, max_attempts=args.max_attempts,
        )
    except (ExtractionError, ValueError) as error:
        logger.error("Extraction failed: %s", error)
        return 1
    print(f"Events extracted: {result.feature_count}")
    print(f"Raw response:     {result.raw_path}")
    print(f"Metadata:         {result.metadata_path}")
    print(f"Attempts:         {result.attempts}")
    print(f"Elapsed:          {result.elapsed_seconds:.2f}s")
    return 0


def run_transform(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    try:
        raw_path = args.raw_file or latest_ok_raw_file(args.raw_dir, args.date)
        payload, window = read_raw(raw_path)
        result = transform_payload(payload, window)
    except (OSError, ValueError) as error:
        logger.error("Transformation failed: %s", error)
        return 1

    out_dir = args.processed_dir / (args.date.isoformat() if args.date else "adhoc")
    outputs = write_outputs(result, out_dir, raw_path.name)
    missing = sum(e.magnitude is None for e in result.events)
    logger.info(
        "Transformed %s: %d in, %d clean, %d quarantined, %d duplicates dropped in %.2fs",
        raw_path.name, result.input_count, len(result.events),
        len(result.quarantined), result.duplicates_dropped, time.perf_counter() - started,
    )
    print(f"Input records:         {result.input_count}")
    print(f"Clean events:          {len(result.events)}  (magnitude not reported: {missing})")
    print(f"Quarantined:           {len(result.quarantined)}")
    print(f"Duplicates dropped:    {result.duplicates_dropped}")
    print(f"Window check:          {'on' if window else 'off (no extraction metadata)'}")
    print(f"Clean file:            {outputs.clean_path}")
    print(f"Quarantine file:       {outputs.quarantine_path}")
    for record in result.quarantined:
        print(f"  quarantined #{record.feature_index} {record.event_id or '<no id>'}: "
              + "; ".join(record.reasons))
    return 0


def run_load(args: argparse.Namespace) -> int:
    db_path = args.db or (DEFAULT_DB if args.date else ADHOC_DB)
    try:
        files = [args.path] if args.path else clean_files_for_day(
            args.processed_dir, args.date.isoformat()
        )
        if args.path and not args.path.exists():
            raise FileNotFoundError(f"{args.path} does not exist")
        con = connect(db_path)
        try:
            results = [load_clean_file(con, path) for path in files]
            [total] = con.execute("SELECT count(*) FROM events").fetchone()
        finally:
            con.close()
    except (OSError, ValueError) as error:
        logger.error("Load failed: %s", error)
        return 1

    print(f"Database: {db_path}")
    for r in results:
        print(f"{r.clean_file}: {_load_line(r)}; {r.elapsed_seconds:.2f}s")
    print(f"Events now in database: {total}")
    return 0


def run_report_command(args: argparse.Namespace) -> int:
    if not args.db.exists():
        logger.error("No database at %s; run `load` or `run` first", args.db)
        return 1
    con = connect(args.db)
    try:
        # One folder per database, so synthetic reports never overwrite real ones.
        report, paths = run_report(con, args.reports_dir / args.db.stem, args.date)
    finally:
        con.close()
    print(format_report(report))
    print()
    for path in paths:
        print(f"CSV written: {path}")
    return 0


COMMANDS = {
    None: run_demo_command,
    "demo": run_demo_command,
    "run": run_pipeline_command,
    "extract": run_extract,
    "transform": run_transform,
    "load": run_load,
    "report": run_report_command,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
