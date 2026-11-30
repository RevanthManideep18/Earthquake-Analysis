"""Offline tests for idempotent DuckDB loading and revision handling."""

import json
from datetime import UTC, datetime

import pytest

from earthquake_pipeline.load import connect, load_clean_file

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def row(event_id="synthetic-1", updated="2026-11-20T00:10:00+00:00", magnitude=2.5, **extra):
    base = {
        "event_id": event_id,
        "occurred_at": "2026-11-20T00:07:09.488000+00:00",
        "updated_at": updated,
        "magnitude": magnitude,
        "place": "Synthetic place",
        "event_type": "earthquake",
        "longitude": -120.0,
        "latitude": 35.0,
        "depth_km": 5.0,
        "source_file": "synthetic.geojson",
    }
    base.update(extra)
    return base


def write_clean(tmp_path, name, rows, quarantine=None):
    path = tmp_path / f"{name}.clean.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    if quarantine is not None:
        (tmp_path / f"{name}.quarantine.jsonl").write_text(
            "".join(json.dumps(q) + "\n" for q in quarantine)
        )
    return path


def stored(con, event_id="synthetic-1"):
    return con.execute(
        "SELECT magnitude, strftime(updated_at, '%Y-%m-%dT%H:%M:%S') FROM events WHERE event_id = ?",
        [event_id],
    ).fetchone()


@pytest.fixture
def con(tmp_path):
    connection = connect(tmp_path / "test.duckdb")
    yield connection
    connection.close()


def test_rerunning_the_same_file_is_idempotent(con, tmp_path):
    path = write_clean(tmp_path, "day", [row("a"), row("b"), row("c", magnitude=None)])

    first = load_clean_file(con, path, NOW)
    second = load_clean_file(con, path, NOW)

    assert (first.inserted, first.updated, first.unchanged) == (3, 0, 0)
    assert (second.inserted, second.updated, second.unchanged) == (0, 0, 3)
    assert con.execute("SELECT count(*) FROM events").fetchone() == (3,)
    assert con.execute("SELECT count(*) FROM load_runs").fetchone() == (2,)


def test_newer_revision_replaces_older(con, tmp_path):
    load_clean_file(con, write_clean(tmp_path, "v1", [row(magnitude=2.5)]), NOW)
    result = load_clean_file(
        con,
        write_clean(tmp_path, "v2", [row(updated="2026-11-20T05:00:00+00:00", magnitude=2.9)]),
        NOW,
    )
    assert result.updated == 1
    assert stored(con) == (2.9, "2026-11-20T05:00:00")


def test_older_revision_never_overwrites_newer(con, tmp_path):
    load_clean_file(
        con, write_clean(tmp_path, "new", [row(updated="2026-11-20T05:00:00+00:00", magnitude=2.9)]), NOW
    )
    result = load_clean_file(
        con, write_clean(tmp_path, "old", [row(updated="2026-11-20T00:10:00+00:00", magnitude=2.5)]), NOW
    )
    assert (result.inserted, result.updated, result.stale_skipped) == (0, 0, 1)
    assert stored(con) == (2.9, "2026-11-20T05:00:00")


def test_equal_revision_keeps_the_stored_row(con, tmp_path):
    load_clean_file(con, write_clean(tmp_path, "first", [row(magnitude=2.5)]), NOW)
    result = load_clean_file(con, write_clean(tmp_path, "tie", [row(magnitude=9.9)]), NOW)
    assert result.unchanged == 1
    assert stored(con)[0] == 2.5


def test_missing_magnitude_is_stored_as_null(con, tmp_path):
    load_clean_file(con, write_clean(tmp_path, "day", [row(magnitude=None)]), NOW)
    assert stored(con)[0] is None


def test_timestamps_round_trip_as_the_same_utc_instant(con, tmp_path):
    load_clean_file(con, write_clean(tmp_path, "day", [row()]), NOW)
    [epoch_ms] = con.execute("SELECT epoch_ms(occurred_at) FROM events").fetchone()
    assert epoch_ms == 1_795_133_229_488


def test_quarantine_is_loaded_once(con, tmp_path):
    quarantine = [{
        "source_file": "synthetic.geojson", "feature_index": 4, "event_id": "bad-1",
        "reasons": ["invalid magnitude 'big': expected a number"],
        "raw_feature": {"id": "bad-1", "properties": {"mag": "big"}},
    }]
    path = write_clean(tmp_path, "day", [row()], quarantine)

    first = load_clean_file(con, path, NOW)
    second = load_clean_file(con, path, NOW)

    assert (first.quarantine_inserted, second.quarantine_inserted) == (1, 0)
    reasons, mag = con.execute(
        "SELECT reasons, json_extract_string(raw_feature, '$.properties.mag') FROM quarantine"
    ).fetchone()
    assert reasons == ["invalid magnitude 'big': expected a number"]
    assert mag == "big"


def test_empty_clean_file_loads_nothing(con, tmp_path):
    result = load_clean_file(con, write_clean(tmp_path, "empty", []), NOW)
    assert (result.rows_in, result.inserted) == (0, 0)
    assert con.execute("SELECT count(*) FROM events").fetchone() == (0,)


def test_failed_load_rolls_back_completely(con, tmp_path):
    load_clean_file(con, write_clean(tmp_path, "good", [row("a")]), NOW)
    bad = write_clean(tmp_path, "bad", [row("b"), row("b")])  # duplicate ID in one file

    with pytest.raises(ValueError, match="repeats 1 event id"):
        load_clean_file(con, bad, NOW)

    assert con.execute("SELECT list(event_id ORDER BY event_id) FROM events").fetchone() == (["a"],)
    assert con.execute("SELECT count(*) FROM load_runs").fetchone() == (1,)
