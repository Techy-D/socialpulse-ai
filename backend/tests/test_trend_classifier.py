"""Tests for Google Trends time-series classification."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.nlp.trend_classifier import classify_trend


def _observations(values: list[float]) -> list[dict[str, object]]:
    """Build deterministic, synthetic weekly observations."""
    start = datetime(2026, 1, 1, tzinfo=UTC)

    return [
        {
            "timestamp": (start + timedelta(days=7 * index)).isoformat(),
            "interest": value,
        }
        for index, value in enumerate(values)
    ]


def _collection(
    values: list[float],
    *,
    source: str = "google_trends",
    status: str = "checked",
    fallback_used: bool = False,
    cache_hit: bool = False,
) -> dict[str, object]:
    """Build a collector-compatible response."""
    return {
        "source": source,
        "query": "sample topic",
        "status": status,
        "fallback_used": fallback_used,
        "cache_hit": cache_hit,
        "data": _observations(values),
    }


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([5, 5, 30, 30], "emerging"),
        ([40, 40, 60, 60], "growing"),
        ([40, 42, 41, 43], "stable"),
        ([70, 70, 40, 40], "declining"),
        ([0, 0, 20, 20], "emerging"),
    ],
)
def test_classifies_expected_momentum(values, expected):
    result = classify_trend(_collection(values))

    assert result.momentum == expected
    assert result.indicators.observation_count == 4
    assert result.reasons
    assert result.quality_status == "live"


def test_returns_insufficient_data_for_short_series():
    result = classify_trend(_collection([10, 20, 30]))

    assert result.momentum == "insufficient_data"
    assert result.confidence == "unavailable"
    assert result.indicators.observation_count == 3
    assert result.indicators.early_average is None
    assert result.warnings


def test_returns_insufficient_data_for_empty_series():
    result = classify_trend(_collection([]))

    assert result.momentum == "insufficient_data"
    assert result.indicators.observation_count == 0


def test_rejects_unsupported_youtube_source():
    collection = _collection(
        [10, 20, 30, 40],
        source="youtube",
    )

    result = classify_trend(collection)

    assert result.momentum == "insufficient_data"
    assert result.indicators.observation_count == 0
    assert any("Only Google Trends" in warning for warning in result.warnings)


def test_failed_collection_without_fallback_is_not_classified():
    result = classify_trend(
        _collection(
            [],
            status="failed",
        )
    )

    assert result.momentum == "insufficient_data"
    assert result.quality_status == "failed"
    assert result.confidence == "unavailable"


def test_failed_collection_with_fallback_can_be_classified():
    result = classify_trend(
        _collection(
            [5, 5, 30, 30],
            status="failed",
            fallback_used=True,
        )
    )

    assert result.momentum == "emerging"
    assert result.quality_status == "seeded_fallback"
    assert result.fallback_used is True
    assert result.confidence == "low"
    assert any("fallback" in warning.lower() for warning in result.warnings)


def test_preserves_cache_metadata():
    result = classify_trend(
        _collection(
            [40, 40, 60, 60],
            cache_hit=True,
        )
    )

    assert result.cache_hit is True


def test_preserves_query_and_source():
    result = classify_trend(_collection([40, 40, 60, 60]))

    assert result.query == "sample topic"
    assert result.source == "google_trends"


def test_sorts_unsorted_observations():
    records = _observations([40, 40, 60, 60])
    records.reverse()

    result = classify_trend(
        {
            **_collection([]),
            "data": records,
        }
    )

    assert result.momentum == "growing"
    assert result.indicators.first_timestamp < result.indicators.last_timestamp


def test_duplicate_timestamp_keeps_last_input_value():
    records = _observations([40, 40, 60, 60])
    records.insert(2, {**records[1], "interest": 50})

    result = classify_trend(
        {
            **_collection([]),
            "data": records,
        }
    )

    assert result.indicators.observation_count == 4
    assert any("Duplicate" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    "invalid_interest",
    ["high", None, True, -1, 101, float("nan"), float("inf")],
)
def test_invalid_interest_returns_insufficient_data(invalid_interest):
    records = _observations([40, 40, 60, 60])
    records[0]["interest"] = invalid_interest

    result = classify_trend(
        {
            **_collection([]),
            "data": records,
        }
    )

    assert result.momentum == "insufficient_data"
    assert any("validation failed" in warning.lower() for warning in result.warnings)


def test_rejects_timezone_naive_timestamp():
    records = _observations([40, 40, 60, 60])
    records[0]["timestamp"] = "2026-01-01T00:00:00"

    result = classify_trend(
        {
            **_collection([]),
            "data": records,
        }
    )

    assert result.momentum == "insufficient_data"
    assert any("timezone" in warning.lower() for warning in result.warnings)


def test_reports_irregular_observation_intervals():
    records = _observations([40, 40, 60, 60])
    records[2]["timestamp"] = "2026-01-20T00:00:00+00:00"

    result = classify_trend(
        {
            **_collection([]),
            "data": records,
        }
    )

    assert any("irregular" in warning.lower() for warning in result.warnings)


def test_rejects_non_mapping_collection():
    with pytest.raises(TypeError, match="collection must be a mapping"):
        classify_trend([])


def test_rejects_non_list_data():
    result = classify_trend(
        {
            **_collection([]),
            "data": "not-a-list",
        }
    )

    assert result.momentum == "insufficient_data"
    assert any("must be a list" in warning for warning in result.warnings)


def test_rejects_unsupported_collection_status():
    result = classify_trend(
        _collection(
            [40, 40, 60, 60],
            status="pending",
        )
    )

    assert result.momentum == "insufficient_data"
    assert any("Unsupported collection status" in warning for warning in result.warnings)


def test_result_contains_classification_timestamp():
    result = classify_trend(_collection([40, 40, 60, 60]))

    assert result.classified_at is not None
    parsed = datetime.fromisoformat(result.classified_at)
    assert parsed.tzinfo is not None


def test_result_serializes_to_dictionary():
    result = classify_trend(_collection([40, 40, 60, 60]))

    serialized = result.to_dict()

    assert serialized["query"] == "sample topic"
    assert serialized["momentum"] == "growing"
    assert serialized["indicators"]["observation_count"] == 4
