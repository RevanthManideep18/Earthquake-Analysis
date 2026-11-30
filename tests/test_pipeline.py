"""End-to-end tests: every stage runs for real except the network,
which is replaced by a fake USGS. Everything is written under tmp_path."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest

from earthquake_pipeline.__main__ import main
from earthquake_pipeline.extract import ExtractionError, HttpResponse, TruncationError
from earthquake_pipeline.pipeline import Paths, run_day, run_fixture

DAY = date(2026, 11, 20)
MIDNIGHT_MS = 1_795_132_800_000  # 2026-11-20T00:00:00Z in epoch milliseconds
FIXTURE = Path(__file__).resolve().parents[1] / "data" / "fixtures" / "synthetic_malformed.geojson"


def quake(event_id, minutes, magnitude, updated_minutes=None):
    time_ms = MIDNIGHT_MS + minutes * 60_000
    return {
        "type": "Feature",
        "id": event_id,
        "properties": {
            "mag": magnitude, "place": f"Synthetic {event_id}", "type": "earthquake",
            "time": time_ms,
            "updated": MIDNIGHT_MS + (updated_minutes or minutes + 5) * 60_000,
        },
        "geometry": {"type": "Point", "coordinates": [-120.0, 35.0, 8.0]},
    }


def response(*features, status=200):
    body = json.dumps({"type": "FeatureCollection", "features": list(features)}).encode()
    return HttpResponse(status, body)


class FakeUsgs:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)

    def __call__(self, url, timeout):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def paths(tmp_path):
    return Paths(tmp_path / "raw", tmp_path / "processed", tmp_path / "wh" / "test.duckdb", tmp_path / "reports")


def clock():
    """A fixed, strictly increasing UTC clock so raw file names never collide."""
    ticks = iter(range(10_000))
    return lambda: datetime(2026, 11, 30, 12, 0, next(ticks) % 60, next(ticks), tzinfo=UTC)


def run(paths, fake, **kwargs):
    return run_day(DAY, paths, http_get=fake, sleep=lambda s: None, now=clock(), **kwargs)


def db_rows(paths, sql):
    con = duckdb.connect(str(paths.db_path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


BAD = {"type": "Feature", "id": "bad-1", "properties": {"mag": "big", "time": MIDNIGHT_MS, "updated": MIDNIGHT_MS},
       "geometry": {"type": "Point", "coordinates": [0, 0, 1]}}


def test_full_run_writes_every_stage(paths):
    summary = run(paths, FakeUsgs(response(quake("a", 10, 4.1), quake("b", 20, None), quake("c", 30, 2.0), BAD)))

    assert summary.extraction.feature_count == 4
    assert summary.extraction.raw_path.exists()
    assert (len(summary.transform.events), len(summary.transform.quarantined)) == (3, 1)
    assert (summary.load.inserted, summary.load.quarantine_inserted) == (3, 1)
    assert db_rows(paths, "SELECT count(*), count(magnitude) FROM events") == [(3, 2)]
    assert summary.report.largest.rows[0][1] == "a"
    assert summary.report.quarantined == 1
    assert {p.name for p in summary.csv_paths} == {"summary.csv", "largest_events.csv"}
    assert all(p.exists() for p in summary.csv_paths)


def test_rerun_with_same_data_changes_nothing(paths):
    same = (quake("a", 10, 4.1), quake("b", 20, 3.0))
    run(paths, FakeUsgs(response(*same)))
    second = run(paths, FakeUsgs(response(*same)))
    assert (second.load.inserted, second.load.updated, second.load.unchanged) == (0, 0, 2)
    assert db_rows(paths, "SELECT count(*) FROM events") == [(2,)]


def test_later_run_applies_revision_and_late_event(paths):
    run(paths, FakeUsgs(response(quake("a", 10, 4.1))))
    revised = quake("a", 10, 4.4, updated_minutes=600)
    later = run(paths, FakeUsgs(response(revised, quake("late", 50, 1.0))))
    assert (later.load.inserted, later.load.updated) == (1, 1)
    assert db_rows(paths, "SELECT magnitude FROM events WHERE event_id = 'a'") == [(4.4,)]


def test_api_failure_stops_before_transform_and_load(paths):
    fake = FakeUsgs(HttpResponse(503, b"down"), TimeoutError("timed out"))
    with pytest.raises(ExtractionError, match="Giving up after 2"):
        run(paths, fake, max_attempts=2)
    assert not paths.processed_dir.exists()
    assert not paths.db_path.exists()


def test_truncated_day_is_never_loaded(paths):
    with pytest.raises(TruncationError):
        run(paths, FakeUsgs(response(quake("a", 1, 1.0), quake("b", 2, 1.0))), limit=2)
    assert len(list(paths.raw_dir.rglob("*.geojson"))) == 1  # raw kept for inspection
    assert not paths.db_path.exists()


def test_empty_day_runs_cleanly(paths):
    summary = run(paths, FakeUsgs(HttpResponse(204, b"")))
    assert summary.load.rows_in == 0
    assert summary.report.summary.rows == []
    assert db_rows(paths, "SELECT count(*) FROM events") == [(0,)]


def test_offline_fixture_run(paths):
    summary = run_fixture(FIXTURE, paths)
    assert summary.extraction is None
    assert (len(summary.transform.events), len(summary.transform.quarantined)) == (2, 4)
    assert summary.transform.duplicates_dropped == 2
    assert summary.report.quarantined == 4


def test_cli_run_returns_1_and_loads_nothing_for_a_future_day(tmp_path):
    db = tmp_path / "cli.duckdb"
    code = main([
        "run", "--date", "2999-01-01", "--raw-dir", str(tmp_path / "raw"),
        "--processed-dir", str(tmp_path / "processed"), "--db", str(db),
        "--reports-dir", str(tmp_path / "reports"),
    ])
    assert code == 1
    assert not db.exists()
