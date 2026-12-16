"""Tests for trend statistical analysis and data quality."""

from datetime import UTC, datetime, timedelta

from app.nlp.trend_analysis import (
    calculate_data_quality,
    calculate_indicators,
)
from app.nlp.trend_models import TrendObservation


def _series(values: list[float]) -> list[TrendObservation]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        TrendObservation(
            timestamp=start + timedelta(days=index * 7),
            interest=value,
        )
        for index, value in enumerate(values)
    ]


def test_calculates_linear_slope_for_increasing_series() -> None:
    indicators = calculate_indicators(_series([10, 20, 30, 40]))

    assert indicators.slope_per_day is not None
    assert round(indicators.slope_per_day, 4) == round(10 / 7, 4)
    assert indicators.direction == "up"


def test_calculates_directional_consistency() -> None:
    indicators = calculate_indicators(_series([10, 20, 30, 40]))

    assert indicators.directional_consistency == 1.0


def test_calculates_peak_and_trough() -> None:
    indicators = calculate_indicators(_series([20, 80, 35, 10]))

    assert indicators.peak_interest == 80
    assert indicators.trough_interest == 10
    assert indicators.peak_timestamp is not None
    assert indicators.trough_timestamp is not None


def test_calculates_acceleration_for_sufficient_series() -> None:
    indicators = calculate_indicators(_series([10, 15, 20, 35, 55, 80]))

    assert indicators.acceleration_per_day is not None
    assert indicators.acceleration_per_day > 0


def test_short_series_still_has_descriptive_statistics() -> None:
    indicators = calculate_indicators(_series([10, 30]))

    assert indicators.observation_count == 2
    assert indicators.slope_per_day is not None
    assert indicators.peak_interest == 30
    assert indicators.early_average is None


def test_regular_series_has_complete_estimated_coverage() -> None:
    quality = calculate_data_quality(_series([10, 20, 30, 40]))

    assert quality.coverage == 1.0
    assert quality.missing_observation_count == 0
    assert quality.interval_regularity == 1.0
    assert quality.score == 1.0


def test_missing_period_reduces_estimated_coverage() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    observations = [
        TrendObservation(start + timedelta(days=day), value)
        for day, value in [(0, 10), (1, 20), (3, 30), (4, 40)]
    ]

    quality = calculate_data_quality(observations)

    assert quality.expected_observation_count == 5
    assert quality.missing_observation_count == 1
    assert quality.coverage == 0.8
    assert quality.irregular_intervals is True


def test_empty_series_has_zero_quality() -> None:
    quality = calculate_data_quality([])

    assert quality.observation_count == 0
    assert quality.coverage == 0.0
    assert quality.score == 0.0
