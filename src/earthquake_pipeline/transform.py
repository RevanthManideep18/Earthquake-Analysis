"""Validate raw USGS GeoJSON and split it into clean events and quarantine.

Rules (each failing rule adds a reason; a record with any reason is
quarantined, never silently repaired):

- ``id``: required, non-empty string.
- ``time`` / ``updated``: required Unix epoch *milliseconds*; converted to
  aware UTC datetimes. ``updated`` may not be earlier than ``time``. When the
  requested window is known, ``time`` must fall inside it.
- ``geometry.coordinates``: required ``[longitude, latitude, depth_km]``.
  Longitude -180..180, latitude -90..90, depth -10..1000 km. Negative depth is
  valid: USGS measures depth from sea level, so events under land above sea
  level have small negative depths.
- ``mag``: ``null`` or absent means *not reported* and is valid (kept as
  ``None``). A non-number, NaN, or a value outside -2..10 is *invalid*.
- ``place`` / ``type``: optional strings.

Duplicate IDs within one response keep the newest ``updated`` revision.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from earthquake_pipeline.parser import Earthquake

logger = logging.getLogger(__name__)

MIN_MAGNITUDE, MAX_MAGNITUDE = -2.0, 10.0
MIN_DEPTH_KM, MAX_DEPTH_KM = -10.0, 1000.0

Window = tuple[datetime, datetime]  # half-open [start, end) in UTC


@dataclass(frozen=True)
class QuarantinedRecord:
    feature_index: int
    event_id: str | None
    reasons: tuple[str, ...]
    raw_feature: Any


@dataclass(frozen=True)
class TransformResult:
    input_count: int
    events: list[Earthquake]
    quarantined: list[QuarantinedRecord]
    duplicates_dropped: int


@dataclass(frozen=True)
class TransformOutputs:
    clean_path: Path
    quarantine_path: Path


def _is_number(value: Any) -> bool:
    # bool is a subclass of int in Python, but True is not a magnitude.
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _timestamp(properties: dict, key: str, reasons: list[str]) -> datetime | None:
    value = properties.get(key)
    if value is None:
        reasons.append(f"missing {key}")
        return None
    if not _is_number(value):
        reasons.append(f"invalid {key} {value!r}: expected epoch milliseconds")
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        reasons.append(f"{key} {value!r} is outside the representable date range")
        return None


def _bounded(value: Any, name: str, low: float, high: float, reasons: list[str]) -> float | None:
    if not _is_number(value):
        reasons.append(f"invalid {name} {value!r}: expected a number")
        return None
    if not low <= value <= high:
        reasons.append(f"{name} {value} outside [{low}, {high}]")
        return None
    return float(value)


def validate_feature(
    feature: Any, window: Window | None = None
) -> tuple[Earthquake | None, list[str]]:
    """Return (event, []) for a valid feature, or (None, reasons) otherwise."""
    if not isinstance(feature, dict):
        return None, ["feature is not a JSON object"]
    reasons: list[str] = []

    event_id = feature.get("id")
    if not isinstance(event_id, str) or not event_id.strip():
        reasons.append("missing or empty event id")

    properties = feature.get("properties")
    if not isinstance(properties, dict):
        reasons.append("missing properties object")
        properties = {}

    occurred_at = _timestamp(properties, "time", reasons)
    updated_at = _timestamp(properties, "updated", reasons)
    if occurred_at and updated_at and updated_at < occurred_at:
        reasons.append("updated is earlier than event time")
    if occurred_at and window and not window[0] <= occurred_at < window[1]:
        reasons.append(
            f"event time {occurred_at.isoformat()} is outside the requested window "
            f"[{window[0].isoformat()}, {window[1].isoformat()})"
        )

    raw_magnitude = properties.get("mag")
    magnitude = None  # None = not reported, which is valid
    if raw_magnitude is not None:
        magnitude = _bounded(raw_magnitude, "magnitude", MIN_MAGNITUDE, MAX_MAGNITUDE, reasons)

    place = properties.get("place")
    if place is not None and not isinstance(place, str):
        reasons.append(f"invalid place {place!r}: expected text")
    event_type = properties.get("type")
    if event_type is not None and not isinstance(event_type, str):
        reasons.append(f"invalid type {event_type!r}: expected text")

    geometry = feature.get("geometry")
    coordinates = geometry.get("coordinates") if isinstance(geometry, dict) else None
    longitude = latitude = depth_km = None
    if not isinstance(coordinates, list) or len(coordinates) != 3:
        reasons.append("missing coordinates: expected [longitude, latitude, depth_km]")
    else:
        longitude = _bounded(coordinates[0], "longitude", -180.0, 180.0, reasons)
        latitude = _bounded(coordinates[1], "latitude", -90.0, 90.0, reasons)
        depth_km = _bounded(coordinates[2], "depth_km", MIN_DEPTH_KM, MAX_DEPTH_KM, reasons)

    if reasons:
        return None, reasons
    return (
        Earthquake(
            event_id=event_id,
            occurred_at=occurred_at,
            updated_at=updated_at,
            magnitude=magnitude,
            place=place,
            longitude=longitude,
            latitude=latitude,
            depth_km=depth_km,
            event_type=event_type,
        ),
        [],
    )


def transform_payload(payload: Any, window: Window | None = None) -> TransformResult:
    """Validate every feature and drop older duplicate revisions."""
    if payload is None:  # an HTTP 204 response has no body at all
        payload = {"type": "FeatureCollection", "features": []}
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise ValueError("payload is not a GeoJSON FeatureCollection")

    features = payload["features"]
    newest: dict[str, Earthquake] = {}
    quarantined: list[QuarantinedRecord] = []
    duplicates = 0

    for index, feature in enumerate(features):
        event, reasons = validate_feature(feature, window)
        if event is None:
            event_id = feature.get("id") if isinstance(feature, dict) else None
            quarantined.append(
                QuarantinedRecord(
                    feature_index=index,
                    event_id=event_id if isinstance(event_id, str) else None,
                    reasons=tuple(reasons),
                    raw_feature=feature,
                )
            )
            continue
        current = newest.get(event.event_id)
        if current is not None:
            duplicates += 1
            if event.updated_at <= current.updated_at:
                continue  # an older (or identical) revision never replaces a newer one
        newest[event.event_id] = event

    events = sorted(newest.values(), key=lambda e: (e.occurred_at, e.event_id))
    return TransformResult(len(features), events, quarantined, duplicates)


def _event_row(event: Earthquake, source_file: str) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "occurred_at": event.occurred_at.isoformat(),
        "updated_at": event.updated_at.isoformat(),
        "magnitude": event.magnitude,
        "place": event.place,
        "event_type": event.event_type,
        "longitude": event.longitude,
        "latitude": event.latitude,
        "depth_km": event.depth_km,
        "source_file": source_file,
    }


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def write_outputs(
    result: TransformResult, out_dir: Path, source_file: str
) -> TransformOutputs:
    """Write clean and quarantine JSON Lines files.

    File names derive from the raw file name, so re-transforming the same raw
    file replaces its outputs instead of piling up copies.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = source_file.removesuffix(".geojson")
    clean_path = out_dir / f"{stem}.clean.jsonl"
    quarantine_path = out_dir / f"{stem}.quarantine.jsonl"
    _write_jsonl(clean_path, [_event_row(e, source_file) for e in result.events])
    _write_jsonl(
        quarantine_path,
        [
            {
                "source_file": source_file,
                "feature_index": q.feature_index,
                "event_id": q.event_id,
                "reasons": list(q.reasons),
                "raw_feature": q.raw_feature,
            }
            for q in result.quarantined
        ],
    )
    return TransformOutputs(clean_path, quarantine_path)


def read_raw(raw_path: Path) -> tuple[Any, Window | None]:
    """Load a raw response and, if its metadata file exists, its time window."""
    body = raw_path.read_bytes()
    payload = json.loads(body) if body.strip() else None
    metadata_path = raw_path.with_name(raw_path.name.removesuffix(".geojson") + ".meta.json")
    window = None
    if metadata_path.exists():
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        window = (
            datetime.fromisoformat(metadata["requested_start_utc"]),
            datetime.fromisoformat(metadata["requested_end_utc_exclusive"]),
        )
    return payload, window


def latest_ok_raw_file(raw_dir: Path, day: date) -> Path:
    """Newest raw response for ``day`` whose extraction outcome was ok."""
    candidates = []
    for metadata_path in (raw_dir / day.isoformat()).glob("*.meta.json"):
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if metadata.get("outcome") == "ok":
            candidates.append((metadata["retrieved_at_utc"], metadata_path.parent / metadata["raw_file"]))
    if not candidates:
        raise FileNotFoundError(
            f"No successful extraction for {day} in {raw_dir}; run `extract --date {day}` first"
        )
    return max(candidates)[1]
