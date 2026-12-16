"""Configurable, deterministic momentum classification rules."""

from __future__ import annotations

from app.nlp.trend_models import Momentum, TrendIndicators, TrendThresholds


def classify_momentum(
    indicators: TrendIndicators,
    thresholds: TrendThresholds | None = None,
) -> tuple[Momentum, tuple[str, ...]]:
    """Classify a trend and return human-readable decision evidence."""
    config = thresholds or TrendThresholds()

    if indicators.observation_count < config.min_observations:
        return (
            "insufficient_data",
            ("Not enough observations to classify this trend.",),
        )

    early = indicators.early_average
    recent = indicators.recent_average
    change = indicators.absolute_change
    percentage = indicators.percentage_change

    if early is None or recent is None or change is None:
        return (
            "insufficient_data",
            ("Required trend indicators are unavailable.",),
        )

    if indicators.baseline_zero and recent >= config.zero_baseline_emerging_min_recent:
        return (
            "emerging",
            (
                "The initial average is zero.",
                "Recent interest exceeds the zero-baseline emerging threshold.",
            ),
        )

    if (
        early <= config.emerging_baseline_max
        and change >= config.emerging_min_absolute_change
        and recent >= config.emerging_min_recent_average
    ):
        return (
            "emerging",
            (
                "The initial interest level is relatively low.",
                "Recent interest shows a substantial absolute increase.",
            ),
        )

    if (
        percentage is not None
        and percentage >= config.min_percentage_change
        and change >= config.min_absolute_change
    ):
        return (
            "growing",
            (
                "Recent interest is meaningfully higher than the initial average.",
                "Both percentage and absolute change exceed their thresholds.",
            ),
        )

    if (
        percentage is not None
        and percentage <= -config.min_percentage_change
        and change <= -config.min_absolute_change
    ):
        return (
            "declining",
            (
                "Recent interest is meaningfully lower than the initial average.",
                "Both percentage and absolute change exceed the decline thresholds.",
            ),
        )

    return (
        "stable",
        (
            "The series has enough observations for classification.",
            "The change does not meet the growing, declining, or emerging thresholds.",
        ),
    )
