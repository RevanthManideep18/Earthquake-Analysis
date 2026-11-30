"""Command-line entry point.

    python -m earthquake_pipeline                       # offline demo (default)
    python -m earthquake_pipeline demo                  # same as above
    python -m earthquake_pipeline extract --date YYYY-MM-DD   # live USGS request
"""

from __future__ import annotations

import argparse
import json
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
from earthquake_pipeline.parser import parse_feature_collection
from earthquake_pipeline.transform import (
    latest_ok_raw_file,
    read_raw,
    transform_payload,
    write_outputs,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = PROJECT_ROOT / "data" / "fixtures" / "synthetic_earthquakes.geojson"
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"

logger = logging.getLogger("earthquake_pipeline")


def run_demo() -> None:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    events = parse_feature_collection(payload)

    print("SYNTHETIC TRAINING DATA ONLY — no USGS API request was made")
    print(f"Parsed events: {len(events)}")
    for event in events:
        magnitude = "missing" if event.magnitude is None else f"M {event.magnitude:.1f}"
        print(
            f"{event.event_id}: {magnitude}; {event.place}; "
            f"{event.occurred_at.isoformat()}; "
            f"lon={event.longitude}, lat={event.latitude}, depth={event.depth_km} km"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m earthquake_pipeline")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("demo", help="parse the offline synthetic fixture")

    extract = commands.add_parser(
        "extract", help="fetch one UTC day from USGS and save the raw response"
    )
    extract.add_argument(
        "--date", required=True, type=date.fromisoformat,
        help="UTC calendar day, e.g. 2026-11-20",
    )
    extract.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    extract.add_argument("--limit", type=int, default=USGS_MAX_LIMIT)
    extract.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    extract.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)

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
    return parser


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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.command in (None, "demo"):
        run_demo()
        return 0
    if args.command == "transform":
        return run_transform(args)

    try:
        result = extract_day(
            args.date,
            args.raw_dir,
            limit=args.limit,
            timeout=args.timeout,
            max_attempts=args.max_attempts,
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


if __name__ == "__main__":
    sys.exit(main())
