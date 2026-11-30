"""Offline tests for validation, quarantine and in-file duplicates."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from earthquake_pipeline.transform import (
    latest_ok_raw_file,
    read_raw,
    transform_payload,
    validate_feature,
    write_outputs,
)

FIXTURES = Path(__file__).resolve().parents[1] / "data" / "fixtures"
T0 = 1_700_000_000_000  # 2023-11-14T22:13:20Z in epoch milliseconds


def feature(**overrides):
    """A valid synthetic feature; pass overrides to break one thing at a time."""
    props = {"mag": 2.5, "place": "Synthetic", "time": T0, "updated": T0 + 1000, "type": "earthquake"}
    props.update(overrides.pop("properties", {}))
    result = {
        "type": "Feature",
        "id": "synthetic-1",
        "properties": props,
        "geometry": {"type": "Point", "coordinates": [-120.0, 35.0, 10.0]},
    }
    result.update(overrides)
    return result


def reasons_for(f, window=None):
    event, reasons = validate_feature(f, window)
    assert event is None
    return " | ".join(reasons)


def test_valid_feature_passes():
    event, reasons = validate_feature(feature())
    assert reasons == []
    assert event.magnitude == 2.5
    assert event.occurred_at == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


@pytest.mark.parametrize("mag", [None, "absent"])
def test_missing_magnitude_is_valid_and_stays_none(mag):
    f = feature(properties={"mag": mag})
    if mag == "absent":
        del f["properties"]["mag"]
    event, reasons = validate_feature(f)
    assert reasons == []
    assert event.magnitude is None


@pytest.mark.parametrize("mag", ["big", "4.5", True, float("nan"), 12.0, -3.0])
def test_invalid_magnitude_is_quarantined(mag):
    assert "magnitude" in reasons_for(feature(properties={"mag": mag}))


def test_negative_magnitude_and_depth_are_real_values():
    event, reasons = validate_feature(
        feature(properties={"mag": -1.26}, geometry={"type": "Point", "coordinates": [0, 0, -2.11]})
    )
    assert reasons == []
    assert (event.magnitude, event.depth_km) == (-1.26, -2.11)


@pytest.mark.parametrize("event_id", [None, "", "   ", 123])
def test_missing_or_bad_id_is_quarantined(event_id):
    assert "event id" in reasons_for(feature(id=event_id))


@pytest.mark.parametrize(
    "props, expected",
    [
        ({"time": None}, "missing time"),
        ({"time": "yesterday"}, "invalid time"),
        ({"updated": None}, "missing updated"),
        ({"time": 10**20}, "outside the representable date range"),
        ({"updated": T0 - 1}, "updated is earlier than event time"),
    ],
)
def test_bad_timestamps_are_quarantined(props, expected):
    assert expected in reasons_for(feature(properties=props))


def test_event_outside_requested_window_is_quarantined():
    window = (datetime(2023, 11, 15, tzinfo=UTC), datetime(2023, 11, 16, tzinfo=UTC))
    assert "outside the requested window" in reasons_for(feature(), window)


@pytest.mark.parametrize(
    "coordinates, expected",
    [
        ([181.0, 0.0, 5.0], "longitude"),
        ([0.0, -91.0, 5.0], "latitude"),
        ([0.0, 0.0, 5000.0], "depth_km"),
        ([0.0, 0.0, None], "depth_km"),
        ([0.0, 0.0], "missing coordinates"),
        (None, "missing coordinates"),
    ],
)
def test_bad_coordinates_are_quarantined(coordinates, expected):
    f = feature(geometry={"type": "Point", "coordinates": coordinates})
    assert expected in reasons_for(f)


def test_all_reasons_are_reported_together():
    f = feature(id="", properties={"mag": "big", "time": None})
    event, reasons = validate_feature(f)
    assert event is None
    assert len(reasons) == 3


def test_non_object_feature_is_quarantined_not_crashing():
    result = transform_payload({"type": "FeatureCollection", "features": ["oops", feature()]})
    assert len(result.events) == 1
    assert result.quarantined[0].reasons == ("feature is not a JSON object",)


def test_duplicate_ids_keep_newest_revision_in_any_order():
    old = feature(properties={"mag": 2.0, "updated": T0 + 1000})
    new = feature(properties={"mag": 2.2, "updated": T0 + 9000})
    for order in ([old, new], [new, old]):
        result = transform_payload({"type": "FeatureCollection", "features": order})
        assert [e.magnitude for e in result.events] == [2.2]
        assert result.duplicates_dropped == 1


@pytest.mark.parametrize("payload", [None, {"type": "FeatureCollection", "features": []}])
def test_empty_responses_produce_no_rows(payload):
    result = transform_payload(payload)
    assert (result.input_count, result.events, result.quarantined) == (0, [], [])


def test_malformed_fixture_end_to_end(tmp_path):
    payload, window = read_raw(FIXTURES / "synthetic_malformed.geojson")
    assert window is None  # fixtures have no extraction metadata

    result = transform_payload(payload, window)
    assert result.input_count == 8
    assert [e.event_id for e in result.events] == ["synthetic-good-001", "synthetic-nomag-002"]
    assert result.events[0].magnitude == 3.3  # newest revision won
    assert result.events[1].magnitude is None  # missing, not invalid
    assert result.duplicates_dropped == 2
    assert [q.event_id for q in result.quarantined] == [
        "synthetic-badmag-003", None, "synthetic-badlat-004", "synthetic-notime-005"
    ]

    outputs = write_outputs(result, tmp_path, "synthetic_malformed.geojson")
    clean = [json.loads(line) for line in outputs.clean_path.read_text().splitlines()]
    quarantine = [json.loads(line) for line in outputs.quarantine_path.read_text().splitlines()]
    assert len(clean) == 2 and len(quarantine) == 4
    assert quarantine[0]["raw_feature"]["properties"]["mag"] == "big"  # original kept

    # Re-running replaces outputs rather than duplicating them.
    write_outputs(result, tmp_path, "synthetic_malformed.geojson")
    assert len(list(tmp_path.iterdir())) == 2


def test_latest_ok_raw_file_skips_failed_extractions(tmp_path):
    day_dir = tmp_path / "2026-11-20"
    day_dir.mkdir()
    for name, retrieved, outcome in [
        ("a", "2026-11-21T00:00:00+00:00", "ok"),
        ("b", "2026-11-22T00:00:00+00:00", "ok"),
        ("c", "2026-11-23T00:00:00+00:00", "TruncationError"),
    ]:
        (day_dir / f"{name}.meta.json").write_text(
            json.dumps({"outcome": outcome, "retrieved_at_utc": retrieved, "raw_file": f"{name}.geojson"})
        )
    assert latest_ok_raw_file(tmp_path, date(2026, 11, 20)).name == "b.geojson"
    with pytest.raises(FileNotFoundError):
        latest_ok_raw_file(tmp_path, date(2026, 11, 21))
