"""Extract one UTC day of earthquakes from the USGS FDSN Event Web Service.

Extraction only fetches and preserves. It does not clean or reshape records:
the exact bytes USGS returned are saved, next to a metadata file describing
where and when they came from. Later milestones read from that saved copy.

API reference: https://earthquake.usgs.gov/fdsnws/event/1/
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

USGS_QUERY_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"
USGS_MAX_LIMIT = 20_000  # the service refuses larger result sets
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_ATTEMPTS = 3
MAX_ATTEMPTS_ALLOWED = 5
MAX_TIMEOUT_SECONDS = 120.0
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
USER_AGENT = "earthquake-data-pipeline-learning/0.1 (python-urllib)"


class ExtractionError(RuntimeError):
    """The day could not be extracted completely and correctly."""


class TruncationError(ExtractionError):
    """USGS returned as many events as we allowed, so some may be missing."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


HttpGet = Callable[[str, float], HttpResponse]


@dataclass(frozen=True)
class ExtractionResult:
    raw_path: Path
    metadata_path: Path
    feature_count: int
    attempts: int
    elapsed_seconds: float


def urllib_get(url: str, timeout: float) -> HttpResponse:
    """Perform one HTTP GET. Network failures raise OSError subclasses."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResponse(status=response.status, body=response.read())
    except urllib.error.HTTPError as error:
        # An HTTP error status is still a response; let the caller decide.
        return HttpResponse(status=error.code, body=error.read())


def day_window(day: date) -> tuple[datetime, datetime]:
    """Return the half-open UTC window [start, end) covering one calendar day."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


def build_query_url(day: date, limit: int) -> str:
    """Build a bounded one-day GeoJSON query.

    FDSN treats endtime as inclusive, so we stop 1 ms before midnight to avoid
    counting an event at exactly 00:00:00.000 in two adjacent days.
    """
    start, end = day_window(day)
    inclusive_end = end - timedelta(milliseconds=1)
    params = {
        "format": "geojson",
        "starttime": start.strftime("%Y-%m-%dT%H:%M:%S.000"),
        "endtime": inclusive_end.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3],
        "orderby": "time-asc",
        "limit": str(limit),
    }
    return f"{USGS_QUERY_URL}?{urllib.parse.urlencode(params)}"


def fetch_with_retries(
    url: str,
    http_get: HttpGet,
    timeout: float,
    max_attempts: int,
    sleep: Callable[[float], None],
    backoff_seconds: float = 2.0,
) -> tuple[HttpResponse, int]:
    """GET the URL, retrying only failures that might succeed next time.

    Retried: network errors/timeouts, HTTP 429 and 5xx.
    Not retried: other 4xx statuses, because the request itself is wrong.
    Returns the response and the number of attempts used.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            response = http_get(url, timeout)
        except OSError as error:  # URLError and TimeoutError are OSErrors
            reason = f"network error: {error}"
        else:
            if response.status in (200, 204):
                return response, attempt
            if response.status not in RETRYABLE_STATUSES:
                snippet = response.body[:200].decode("utf-8", "replace")
                raise ExtractionError(
                    f"USGS returned HTTP {response.status} (not retried): {snippet}"
                )
            reason = f"HTTP {response.status}"

        if attempt == max_attempts:
            raise ExtractionError(
                f"Giving up after {attempt} attempt(s); last failure: {reason}"
            )
        delay = backoff_seconds * 2 ** (attempt - 1)
        logger.warning(
            "Attempt %d/%d failed (%s); retrying in %.1fs",
            attempt, max_attempts, reason, delay,
        )
        sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def _count_features(response: HttpResponse) -> int:
    """Check the body is a GeoJSON FeatureCollection and count its features."""
    if response.status == 204 or not response.body.strip():
        return 0  # 204 No Content: USGS found no events
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError as error:
        raise ExtractionError(f"Response is not valid JSON: {error}") from error
    if (
        not isinstance(payload, dict)
        or payload.get("type") != "FeatureCollection"
        or not isinstance(payload.get("features"), list)
    ):
        raise ExtractionError("Response is not a GeoJSON FeatureCollection")
    return len(payload["features"])


def _write_atomically(path: Path, data: bytes) -> None:
    """Write via a temp file + rename so a crash never leaves half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def extract_day(
    day: date,
    raw_dir: Path,
    *,
    limit: int = USGS_MAX_LIMIT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    http_get: HttpGet = urllib_get,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ExtractionResult:
    """Fetch one UTC day, preserve the raw response, then verify it.

    The raw file is saved *before* validation, so even a bad or truncated
    response is kept for inspection; its metadata records the outcome.
    """
    if not 1 <= limit <= USGS_MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {USGS_MAX_LIMIT}")
    if not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout must be > 0 and <= {MAX_TIMEOUT_SECONDS} seconds")
    if not 1 <= max_attempts <= MAX_ATTEMPTS_ALLOWED:
        raise ValueError(f"max_attempts must be between 1 and {MAX_ATTEMPTS_ALLOWED}")

    today = now().date()
    if day > today:
        raise ValueError(f"{day} is in the future (UTC today is {today})")
    day_complete = day < today
    if not day_complete:
        logger.warning("%s is still in progress in UTC; results will be partial", day)

    url = build_query_url(day, limit)
    start, end = day_window(day)
    logger.info("Requesting %s", url)
    started = time.perf_counter()
    response, attempts = fetch_with_retries(url, http_get, timeout, max_attempts, sleep)
    retrieved_at = now()

    # Validate, but remember the problem until the raw copy is safely saved.
    problem: ExtractionError | None = None
    feature_count: int | None = None
    try:
        feature_count = _count_features(response)
        if feature_count >= limit:
            raise TruncationError(
                f"Received {feature_count} events, equal to the limit of {limit}; "
                "more events may exist. Narrow the window or raise the limit."
            )
    except ExtractionError as error:
        problem = error

    day_dir = raw_dir / day.isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    stem = f"usgs_{day.isoformat()}_retrieved_{retrieved_at:%Y%m%dT%H%M%S%fZ}"
    raw_path = day_dir / f"{stem}.geojson"
    metadata_path = day_dir / f"{stem}.meta.json"

    metadata = {
        "source_url": url,
        "requested_start_utc": start.isoformat(),
        "requested_end_utc_exclusive": end.isoformat(),
        "day_complete_at_retrieval": day_complete,
        "retrieved_at_utc": retrieved_at.isoformat(),
        "http_status": response.status,
        "attempts": attempts,
        "limit": limit,
        "feature_count": feature_count,
        "byte_count": len(response.body),
        "sha256": hashlib.sha256(response.body).hexdigest(),
        "outcome": "ok" if problem is None else type(problem).__name__,
        "problem": None if problem is None else str(problem),
        "raw_file": raw_path.name,
    }
    _write_atomically(raw_path, response.body)
    _write_atomically(
        metadata_path, (json.dumps(metadata, indent=2) + "\n").encode("utf-8")
    )
    elapsed = time.perf_counter() - started

    if problem is not None:
        logger.error("Saved raw response to %s, but: %s", raw_path, problem)
        raise problem

    logger.info(
        "Extracted %d events for %s in %.2fs (%d attempt(s)); raw saved to %s",
        feature_count, day, elapsed, attempts, raw_path,
    )
    return ExtractionResult(raw_path, metadata_path, feature_count, attempts, elapsed)
