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

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = PROJECT_ROOT / "data" / "fixtures" / "synthetic_earthquakes.geojson"
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"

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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.command in (None, "demo"):
        run_demo()
        return 0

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
