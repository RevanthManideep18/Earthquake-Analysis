"""Offline tests for SQL reports and CSV output."""

import csv
import json
from datetime import UTC, date, datetime

import pytest

from earthquake_pipeline.load import connect, load_clean_file
from earthquake_pipeline.report import build_report, format_report, write_csvs

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def event(i, magnitude, event_type="earthquake", day="2026-11-20"):
    return {
        "event_id": f"synthetic-{i:02d}",
        "occurred_at": f"{day}T{i % 24:02d}:00:00+00:00",
        "updated_at": f"{day}T{i % 24:02d}:30:00+00:00",
        "magnitude": magnitude,
        "place": f"Synthetic place {i}",
        "event_type": event_type,
        "longitude": 0.0,
        "latitude": 0.0,
        "depth_km": 10.0,
        "source_file": f"usgs_{day}_retrieved_x.geojson",
    }


@pytest.fixture
def con(tmp_path):
    rows = [event(i, 1.0 + i / 10) for i in range(12)]           # 1.0 .. 2.1
    rows.append(event(12, None))                                  # not reported
    rows.append(event(13, 1.5, event_type="quarry blast"))
    rows.append(event(14, 6.0, day="2026-11-21"))                 # different day
    path = tmp_path / "x.clean.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "x.quarantine.jsonl").write_text(json.dumps({
        "source_file": "usgs_2026-11-20_retrieved_x.geojson", "feature_index": 99,
        "event_id": None, "reasons": ["missing or empty event id"], "raw_feature": {},
    }) + "\n")
    connection = connect(tmp_path / "test.duckdb")
    load_clean_file(connection, path, NOW)
    yield connection
    connection.close()


def test_summary_counts_and_magnitude_stats_ignore_missing(con):
    report = build_report(con, date(2026, 11, 20))
    rows = {r[0]: r for r in report.summary.rows}
    assert report.summary.columns[:4] == [
        "event_type", "events", "magnitude_reported", "magnitude_missing"
    ]
    # earthquake: 13 events, 12 with magnitude 1.0..2.1, 1 missing
    assert rows["earthquake"][1:] == (13, 12, 1, 1.0, 1.55, 1.55, 2.1)
    assert rows["quarry blast"][1:4] == (1, 1, 0)
    assert rows["ALL TYPES"][1:4] == (14, 13, 1)
    assert report.summary.rows[-1][0] == "ALL TYPES"  # total row last
    assert report.quarantined == 1


def test_largest_events_are_top_ten_and_skip_missing(con):
    report = build_report(con, date(2026, 11, 20))
    largest = report.largest.rows
    assert len(largest) == 10
    assert [r[0] for r in largest] == list(range(1, 11))
    magnitudes = [r[3] for r in largest]
    assert magnitudes == sorted(magnitudes, reverse=True)
    assert magnitudes[0] == 2.1
    assert all(m is not None for m in magnitudes)
    assert largest[0][2] == "2026-11-20 11:00:00 UTC"


def test_day_filter_excludes_other_days_and_all_includes_them(con):
    assert build_report(con, date(2026, 11, 21)).largest.rows[0][3] == 6.0
    assert build_report(con, date(2026, 11, 21)).quarantined == 0
    everything = build_report(con)
    assert {r[0]: r[1] for r in everything.summary.rows}["ALL TYPES"] == 15
    assert everything.largest.rows[0][3] == 6.0


def test_empty_period_reports_no_events(con):
    report = build_report(con, date(2020, 1, 1))
    assert report.summary.rows == [] and report.largest.rows == []
    assert "No events loaded" in format_report(report)


def test_csv_files_match_the_report(con, tmp_path):
    report = build_report(con, date(2026, 11, 20))
    summary_path, largest_path = write_csvs(report, tmp_path / "reports")

    with summary_path.open() as handle:
        summary = list(csv.reader(handle))
    with largest_path.open() as handle:
        largest = list(csv.reader(handle))

    assert summary_path.parent.name == "2026-11-20"
    assert summary[0] == report.summary.columns
    assert len(summary) == 1 + len(report.summary.rows)
    assert largest[0][:4] == ["rank", "event_id", "occurred_at_utc", "magnitude"]
    assert len(largest) == 11
