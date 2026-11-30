"""Run the stages in order: extract → transform → load → report.

The orchestrator owns no business rules. It calls each stage's public
function, passes one stage's output to the next, and stops at the first
failure, so a failed or truncated download never reaches the database.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from earthquake_pipeline.extract import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_TIMEOUT_SECONDS,
    USGS_MAX_LIMIT,
    ExtractionResult,
    HttpGet,
    extract_day,
    urllib_get,
)
from earthquake_pipeline.load import LoadResult, connect, load_clean_file
from earthquake_pipeline.report import Report, run_report
from earthquake_pipeline.transform import TransformResult, read_raw, transform_payload, write_outputs

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Paths:
    raw_dir: Path
    processed_dir: Path
    db_path: Path
    reports_dir: Path


@dataclass(frozen=True)
class RunSummary:
    source_file: str
    extraction: ExtractionResult | None  # None for the offline demo
    transform: TransformResult
    load: LoadResult
    report: Report
    csv_paths: list[Path]
    elapsed_seconds: float


def _transform_load_report(
    raw_path: Path,
    processed_dir: Path,
    paths: Paths,
    report_day: date | None,
    extraction: ExtractionResult | None,
    started: float,
    loaded_at: datetime,
) -> RunSummary:
    payload, window = read_raw(raw_path)
    transformed = transform_payload(payload, window)
    outputs = write_outputs(transformed, processed_dir, raw_path.name)
    logger.info(
        "Transform: %d in, %d clean, %d quarantined, %d duplicates dropped",
        transformed.input_count, len(transformed.events),
        len(transformed.quarantined), transformed.duplicates_dropped,
    )

    con = connect(paths.db_path)
    try:
        loaded = load_clean_file(con, outputs.clean_path, loaded_at)
        # One report folder per database, so demo reports never overwrite real ones.
        report, csv_paths = run_report(con, paths.reports_dir / paths.db_path.stem, report_day)
    finally:
        con.close()

    elapsed = time.perf_counter() - started
    logger.info("Pipeline finished for %s in %.2fs", raw_path.name, elapsed)
    return RunSummary(raw_path.name, extraction, transformed, loaded, report, csv_paths, elapsed)


def run_day(
    day: date,
    paths: Paths,
    *,
    limit: int = USGS_MAX_LIMIT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    http_get: HttpGet = urllib_get,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunSummary:
    """Live mode: one UTC day from USGS all the way to a report.

    Raises ExtractionError (including TruncationError) or ValueError before
    anything is transformed or loaded.
    """
    started = time.perf_counter()
    extraction = extract_day(
        day, paths.raw_dir, limit=limit, timeout=timeout, max_attempts=max_attempts,
        http_get=http_get, sleep=sleep, now=now,
    )
    return _transform_load_report(
        extraction.raw_path, paths.processed_dir / day.isoformat(), paths,
        day, extraction, started, now(),
    )


def run_fixture(fixture: Path, paths: Paths) -> RunSummary:
    """Offline mode: a synthetic file through transform, load and report."""
    started = time.perf_counter()
    return _transform_load_report(
        fixture, paths.processed_dir / "adhoc", paths, None, None, started, datetime.now(UTC),
    )
