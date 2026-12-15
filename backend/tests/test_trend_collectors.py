"""Tests for Google Trends and YouTube trend collectors."""

from datetime import datetime

import pytest

from app.nlp.trend_collectors import TrendCollector


def test_google_trends_collection_success():
    sample = [{"timestamp": "2026-12-14T10:00:00+00:00", "interest": 75}]
    calls = []

    def google_provider(keyword, geo, timeframe):
        calls.append((keyword, geo, timeframe))
        return sample

    collector = TrendCollector(google_provider=google_provider)
    result = collector.collect_google_trends("  AI tools  ")

    assert result["source"] == "google_trends"
    assert result["query"] == "AI tools"
    assert result["status"] == "checked"
    assert result["fallback_used"] is False
    assert result["cache_hit"] is False
    assert result["data"] == sample
    assert calls == [("AI tools", "IN", "now 7-d")]


def test_youtube_search_collection_success():
    sample = [
        {
            "video_id": "abc123",
            "title": "AI trends",
            "channel": "Tech Channel",
            "published_at": "2026-12-14T09:00:00Z",
            "url": "https://www.youtube.com/watch?v=abc123",
        }
    ]
    calls = []

    def youtube_provider(query, api_key, region, limit):
        calls.append((query, api_key, region, limit))
        return sample

    collector = TrendCollector(
        youtube_provider=youtube_provider,
        youtube_api_key="test-api-key",
    )
    result = collector.collect_youtube_search("AI trends", limit=5)

    assert result["source"] == "youtube_search"
    assert result["status"] == "checked"
    assert result["data"] == sample
    assert calls == [("AI trends", "test-api-key", "IN", 5)]


def test_google_trends_uses_cache():
    calls = []

    def google_provider(keyword, geo, timeframe):
        calls.append(keyword)
        return [{"interest": 50}]

    collector = TrendCollector(google_provider=google_provider)

    first = collector.collect_google_trends("AI")
    second = collector.collect_google_trends("AI")

    assert len(calls) == 1
    assert first["cache_hit"] is False
    assert second["cache_hit"] is True
    assert second["data"] == first["data"]


def test_cached_result_is_a_deep_copy():
    collector = TrendCollector(
        google_provider=lambda *_: [{"interest": 50}],
    )

    first = collector.collect_google_trends("AI")
    first["data"][0]["interest"] = 0

    second = collector.collect_google_trends("AI")

    assert second["data"][0]["interest"] == 50


def test_expired_cache_calls_provider_again(monkeypatch):
    current_time = [100.0]
    calls = []

    monkeypatch.setattr(
        "app.nlp.trend_collectors.time.monotonic",
        lambda: current_time[0],
    )

    def google_provider(*_):
        calls.append(True)
        return [{"interest": len(calls)}]

    collector = TrendCollector(
        cache_ttl=10,
        google_provider=google_provider,
    )

    collector.collect_google_trends("AI")
    current_time[0] = 111.0
    result = collector.collect_google_trends("AI")

    assert len(calls) == 2
    assert result["cache_hit"] is False
    assert result["data"] == [{"interest": 2}]


def test_google_failure_uses_seeded_fallback():
    seeded = [{"timestamp": "2026-12-14T10:00:00+00:00", "interest": 40}]

    def failing_provider(*_):
        raise RuntimeError("Google Trends unavailable")

    collector = TrendCollector(google_provider=failing_provider)
    result = collector.collect_google_trends("AI", seeded_data=seeded)

    assert result["status"] == "failed"
    assert result["fallback_used"] is True
    assert result["data"] == seeded
    assert result["cache_hit"] is False


def test_youtube_missing_api_key_uses_seeded_fallback():
    seeded = [{"video_id": "seed123", "title": "Seeded video"}]
    collector = TrendCollector(
        youtube_provider=lambda *_: pytest.fail("Provider should not be called"),
        youtube_api_key="",
    )

    result = collector.collect_youtube_search("AI", seeded_data=seeded)

    assert result["status"] == "failed"
    assert result["fallback_used"] is True
    assert result["data"] == seeded


def test_youtube_failure_without_fallback_returns_empty_data():
    def failing_provider(*_):
        raise RuntimeError("YouTube unavailable")

    collector = TrendCollector(
        youtube_provider=failing_provider,
        youtube_api_key="test-key",
    )
    result = collector.collect_youtube_search("AI")

    assert result["status"] == "failed"
    assert result["fallback_used"] is False
    assert result["data"] == []


def test_clear_cache_removes_cached_results():
    calls = []

    def google_provider(*_):
        calls.append(True)
        return [{"interest": 60}]

    collector = TrendCollector(google_provider=google_provider)

    collector.collect_google_trends("AI")
    collector.clear_cache()
    result = collector.collect_google_trends("AI")

    assert len(calls) == 2
    assert result["cache_hit"] is False


def test_empty_google_keyword_is_rejected():
    collector = TrendCollector()

    with pytest.raises(ValueError, match="keyword"):
        collector.collect_google_trends("  ")


def test_empty_youtube_query_is_rejected():
    collector = TrendCollector()

    with pytest.raises(ValueError, match="query"):
        collector.collect_youtube_search("  ")


@pytest.mark.parametrize("limit", [0, 51, -1])
def test_invalid_youtube_limit_is_rejected(limit):
    collector = TrendCollector()

    with pytest.raises(ValueError, match="limit"):
        collector.collect_youtube_search("AI", limit=limit)


def test_negative_cache_ttl_is_rejected():
    with pytest.raises(ValueError, match="cache_ttl"):
        TrendCollector(cache_ttl=-1)


def test_checked_at_is_timezone_aware():
    collector = TrendCollector(google_provider=lambda *_: [])
    result = collector.collect_google_trends("AI")

    timestamp = datetime.fromisoformat(result["checked_at"])

    assert timestamp.tzinfo is not None
    assert timestamp.utcoffset().total_seconds() == 0
