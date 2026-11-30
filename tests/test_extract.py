"""Offline tests for extraction. No test here touches the network:
a fake ``http_get`` stands in for USGS and a fake ``sleep`` records delays."""

import json
from datetime import UTC, date, datetime
from urllib.parse import parse_qs, urlparse

import pytest

from earthquake_pipeline.extract import (
    ExtractionError,
    HttpResponse,
    TruncationError,
    build_query_url,
    extract_day,
)

DAY = date(2026, 11, 20)
FIXED_NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)


def feature_collection(n: int) -> bytes:
    features = [
        {"type": "Feature", "id": f"synthetic-{i}", "properties": {}, "geometry": None}
        for i in range(n)
    ]
    return json.dumps({"type": "FeatureCollection", "features": features}).encode()


class FakeUsgs:
    """Returns scripted responses (or raises scripted errors) in order."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def run(tmp_path, fake, **kwargs):
    sleeps = []
    result = extract_day(
        DAY, tmp_path, http_get=fake, sleep=sleeps.append, now=lambda: FIXED_NOW,
        **kwargs,
    )
    return result, sleeps


def saved_metadata(tmp_path):
    [meta_file] = (tmp_path / DAY.isoformat()).glob("*.meta.json")
    return json.loads(meta_file.read_text())


def test_query_url_covers_exactly_one_utc_day():
    query = parse_qs(urlparse(build_query_url(DAY, limit=500)).query)
    assert query["starttime"] == ["2026-11-20T00:00:00.000"]
    assert query["endtime"] == ["2026-11-20T23:59:59.999"]
    assert query["format"] == ["geojson"]
    assert query["limit"] == ["500"]


def test_success_preserves_exact_bytes_and_metadata(tmp_path):
    body = feature_collection(3)
    result, sleeps = run(tmp_path, FakeUsgs(HttpResponse(200, body)))

    assert result.feature_count == 3
    assert result.attempts == 1
    assert sleeps == []
    assert result.raw_path.read_bytes() == body  # byte-for-byte original
    meta = saved_metadata(tmp_path)
    assert meta["outcome"] == "ok"
    assert meta["requested_start_utc"] == "2026-11-20T00:00:00+00:00"
    assert meta["requested_end_utc_exclusive"] == "2026-11-21T00:00:00+00:00"
    assert meta["retrieved_at_utc"] == "2026-11-23T12:00:00+00:00"
    assert meta["source_url"].startswith("https://earthquake.usgs.gov/fdsnws/event/1/query?")
    assert meta["day_complete_at_retrieval"] is True


def test_timeout_is_passed_to_every_request(tmp_path):
    fake = FakeUsgs(HttpResponse(200, feature_collection(0)))
    run(tmp_path, fake, timeout=7.5)
    assert fake.calls[0][1] == 7.5


def test_retries_transient_failures_then_succeeds(tmp_path):
    fake = FakeUsgs(
        TimeoutError("timed out"),
        HttpResponse(503, b"busy"),
        HttpResponse(200, feature_collection(1)),
    )
    result, sleeps = run(tmp_path, fake)
    assert result.attempts == 3
    assert sleeps == [2.0, 4.0]  # exponential backoff


def test_gives_up_after_max_attempts_and_saves_nothing(tmp_path):
    fake = FakeUsgs(*[HttpResponse(500, b"error")] * 2)
    with pytest.raises(ExtractionError, match="Giving up after 2"):
        run(tmp_path, fake, max_attempts=2)
    assert len(fake.calls) == 2
    assert not any(tmp_path.iterdir())


def test_client_error_is_not_retried(tmp_path):
    fake = FakeUsgs(HttpResponse(400, b"Bad Request: bad date"))
    with pytest.raises(ExtractionError, match="HTTP 400"):
        run(tmp_path, fake)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "response",
    [HttpResponse(204, b""), HttpResponse(200, feature_collection(0))],
    ids=["http-204-no-content", "empty-feature-collection"],
)
def test_empty_responses_are_valid_zero_event_days(tmp_path, response):
    result, _ = run(tmp_path, FakeUsgs(response))
    assert result.feature_count == 0
    assert saved_metadata(tmp_path)["http_status"] == response.status


def test_truncation_is_detected_but_raw_is_still_saved(tmp_path):
    with pytest.raises(TruncationError):
        run(tmp_path, FakeUsgs(HttpResponse(200, feature_collection(5))), limit=5)
    meta = saved_metadata(tmp_path)
    assert meta["outcome"] == "TruncationError"
    assert meta["feature_count"] == 5


def test_invalid_json_is_rejected_but_preserved(tmp_path):
    with pytest.raises(ExtractionError, match="not valid JSON"):
        run(tmp_path, FakeUsgs(HttpResponse(200, b"<html>maintenance</html>")))
    assert saved_metadata(tmp_path)["outcome"] == "ExtractionError"


def test_future_day_is_rejected_before_any_request(tmp_path):
    fake = FakeUsgs()
    with pytest.raises(ValueError, match="future"):
        extract_day(date(2026, 11, 24), tmp_path, http_get=fake, now=lambda: FIXED_NOW)
    assert fake.calls == []


@pytest.mark.parametrize(
    "kwargs", [{"limit": 0}, {"limit": 20_001}, {"timeout": 0}, {"max_attempts": 6}]
)
def test_unbounded_settings_are_rejected(tmp_path, kwargs):
    with pytest.raises(ValueError):
        run(tmp_path, FakeUsgs(), **kwargs)
