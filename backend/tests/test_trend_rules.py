"""Tests for threshold configuration and classification boundaries."""

import pytest

from app.nlp.trend_models import TrendThresholds


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_observations": 3},
        {"min_observations": 0},
        {"min_observations": True},
        {"min_absolute_change": -1},
        {"min_absolute_change": 101},
        {"min_percentage_change": -1},
        {"emerging_baseline_max": float("inf")},
        {"emerging_min_recent_average": float("nan")},
        {"zero_baseline_emerging_min_recent": True},
    ],
)
def test_rejects_invalid_threshold_configuration(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        TrendThresholds(**kwargs)


def test_accepts_default_threshold_configuration() -> None:
    thresholds = TrendThresholds()

    assert thresholds.min_observations == 4
    assert thresholds.min_absolute_change == 8.0


def test_accepts_valid_custom_threshold_configuration() -> None:
    thresholds = TrendThresholds(
        min_observations=6,
        min_absolute_change=12.0,
        min_percentage_change=25.0,
    )

    assert thresholds.min_observations == 6
    assert thresholds.min_absolute_change == 12.0
    assert thresholds.min_percentage_change == 25.0
