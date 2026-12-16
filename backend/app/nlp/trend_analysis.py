"""Validation, normalization, statistical analysis, and quality checks."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from itertools import pairwise
from statistics import fmean, median, pstdev
from typing import Any

from app.nlp.trend_models import (
    TrendDataQuality,
    TrendIndicators,
    TrendObservation,
)

MIN_OBSERVATIONS = 4
MIN_WINDOW_OBSERVATIONS = 2
MAX_INTEREST = 100.0
MIN_INTEREST = 0.0


def parse_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 string")

    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"invalid timestamp: {value!r}") from exc

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")

    return parsed.astimezone(UTC)


def normalize_observations(
    records: list[dict[str, Any]],
) -> tuple[list[TrendObservation], list[str]]:
    """Validate records, retain the last duplicate, and sort chronologically."""
    if not isinstance(records, list):
        raise TypeError("observations must be a list")

    normalized: dict[datetime, TrendObservation] = {}
    warnings: list[str] = []

    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise TypeError(f"observation at index {index} must be an object")

        timestamp = parse_timestamp(record.get("timestamp"))
        raw_interest = record.get("interest")

        if isinstance(raw_interest, bool) or not isinstance(raw_interest, (int, float)):
            raise TypeError(f"interest at index {index} must be numeric")

        interest = float(raw_interest)

        if not math.isfinite(interest):
            raise ValueError(f"interest at index {index} must be finite")

        if not MIN_INTEREST <= interest <= MAX_INTEREST:
            raise ValueError(
                f"interest at index {index} must be between {MIN_INTEREST:g} and {MAX_INTEREST:g}"
            )

        if timestamp in normalized:
            warnings.append(f"Duplicate timestamp at index {index}; last occurrence retained.")

        normalized[timestamp] = TrendObservation(
            timestamp=timestamp,
            interest=interest,
        )

    observations = sorted(
        normalized.values(),
        key=lambda observation: observation.timestamp,
    )

    if len(observations) < len(records):
        warnings.append("Duplicate observations were removed.")

    if len(observations) >= 2:
        intervals = [
            (right.timestamp - left.timestamp).total_seconds()
            for left, right in pairwise(observations)
        ]
        if len(set(intervals)) > 1:
            warnings.append("Observation intervals are irregular.")

    return observations, warnings


def _calculate_slope(
    observations: list[TrendObservation],
) -> float | None:
    """Calculate ordinary least-squares slope in interest points per day."""
    if len(observations) < 2:
        return None

    origin = observations[0].timestamp
    x_values = [(item.timestamp - origin).total_seconds() / 86400 for item in observations]
    y_values = [item.interest for item in observations]

    x_mean = fmean(x_values)
    y_mean = fmean(y_values)
    denominator = sum((x - x_mean) ** 2 for x in x_values)

    if denominator == 0:
        return None

    numerator = sum((x - x_mean) * (y - y_mean) for x, y in zip(x_values, y_values, strict=True))
    return numerator / denominator


def _calculate_directional_consistency(
    observations: list[TrendObservation],
    direction: str,
) -> float | None:
    """Measure the share of non-flat movements aligned with the overall direction."""
    if len(observations) < 2 or direction not in {"up", "down"}:
        return None

    changes = [right.interest - left.interest for left, right in pairwise(observations)]
    movements = [change for change in changes if change != 0]

    if not movements:
        return 0.0

    aligned = sum(
        1
        for change in movements
        if (direction == "up" and change > 0) or (direction == "down" and change < 0)
    )
    return aligned / len(movements)


def _calculate_acceleration(
    observations: list[TrendObservation],
) -> float | None:
    """Compare slopes of the first and second halves of the series."""
    if len(observations) < 4:
        return None

    midpoint = len(observations) // 2
    first_half = observations[: midpoint + 1]
    second_half = observations[midpoint:]

    first_slope = _calculate_slope(first_half)
    second_slope = _calculate_slope(second_half)

    if first_slope is None or second_slope is None:
        return None

    return second_slope - first_slope


def calculate_data_quality(
    observations: list[TrendObservation],
) -> TrendDataQuality:
    """Estimate temporal coverage and interval regularity.

    Expected observations are estimated from the median observed interval.
    This is a diagnostic estimate, not proof that the source should have
    returned every inferred timestamp.
    """
    count = len(observations)

    if count < 2:
        return TrendDataQuality(
            observation_count=count,
            expected_observation_count=count,
            missing_observation_count=0,
            coverage=1.0 if count else 0.0,
            interval_regularity=1.0 if count else 0.0,
            score=1.0 if count else 0.0,
            irregular_intervals=False,
        )

    intervals = [
        (right.timestamp - left.timestamp).total_seconds() for left, right in pairwise(observations)
    ]
    typical_interval = median(intervals)

    if typical_interval <= 0:
        raise ValueError("observation timestamps must be strictly increasing")

    span = (observations[-1].timestamp - observations[0].timestamp).total_seconds()
    expected_count = max(count, round(span / typical_interval) + 1)
    missing_count = max(0, expected_count - count)
    coverage = min(1.0, count / expected_count)

    mean_interval = fmean(intervals)
    interval_deviation = pstdev(intervals) / mean_interval if mean_interval > 0 else 1.0
    interval_regularity = max(0.0, 1.0 - min(interval_deviation, 1.0))
    irregular = len(set(intervals)) > 1

    score = (coverage * 0.65) + (interval_regularity * 0.35)

    return TrendDataQuality(
        observation_count=count,
        expected_observation_count=expected_count,
        missing_observation_count=missing_count,
        coverage=round(coverage, 4),
        interval_regularity=round(interval_regularity, 4),
        score=round(score, 4),
        irregular_intervals=irregular,
    )


def calculate_indicators(
    observations: list[TrendObservation],
) -> TrendIndicators:
    """Calculate descriptive statistics and temporal quality indicators."""
    count = len(observations)

    if count == 0:
        return TrendIndicators(
            observation_count=0,
            first_timestamp=None,
            last_timestamp=None,
            early_average=None,
            recent_average=None,
            absolute_change=None,
            percentage_change=None,
            volatility=None,
            direction="unknown",
        )

    observations = sorted(observations, key=lambda item: item.timestamp)
    first = observations[0]
    last = observations[-1]
    values = [item.interest for item in observations]

    quality = calculate_data_quality(observations)
    slope = _calculate_slope(observations)

    peak = max(observations, key=lambda item: item.interest)
    trough = min(observations, key=lambda item: item.interest)

    if count < MIN_OBSERVATIONS:
        return TrendIndicators(
            observation_count=count,
            first_timestamp=first.timestamp.isoformat(),
            last_timestamp=last.timestamp.isoformat(),
            early_average=None,
            recent_average=None,
            absolute_change=None,
            percentage_change=None,
            volatility=round(pstdev(values), 4) if count > 1 else 0.0,
            direction="unknown",
            slope_per_day=round(slope, 6) if slope is not None else None,
            peak_interest=peak.interest,
            peak_timestamp=peak.timestamp.isoformat(),
            trough_interest=trough.interest,
            trough_timestamp=trough.timestamp.isoformat(),
            data_quality=quality,
        )

    window_size = max(MIN_WINDOW_OBSERVATIONS, count // 3)
    early_values = values[:window_size]
    recent_values = values[-window_size:]

    early_average = fmean(early_values)
    recent_average = fmean(recent_values)
    absolute_change = recent_average - early_average
    baseline_zero = early_average == 0

    percentage_change = None if baseline_zero else (absolute_change / early_average) * 100

    if absolute_change > 0:
        direction = "up"
    elif absolute_change < 0:
        direction = "down"
    else:
        direction = "flat"

    consistency = _calculate_directional_consistency(observations, direction)

    acceleration = _calculate_acceleration(observations)

    return TrendIndicators(
        observation_count=count,
        first_timestamp=first.timestamp.isoformat(),
        last_timestamp=last.timestamp.isoformat(),
        early_average=round(early_average, 4),
        recent_average=round(recent_average, 4),
        absolute_change=round(absolute_change, 4),
        percentage_change=(round(percentage_change, 4) if percentage_change is not None else None),
        volatility=round(pstdev(values), 4),
        direction=direction,
        baseline_zero=baseline_zero,
        slope_per_day=round(slope, 6) if slope is not None else None,
        directional_consistency=(round(consistency, 4) if consistency is not None else None),
        acceleration_per_day=(round(acceleration, 6) if acceleration is not None else None),
        peak_interest=peak.interest,
        peak_timestamp=peak.timestamp.isoformat(),
        trough_interest=trough.interest,
        trough_timestamp=trough.timestamp.isoformat(),
        data_quality=quality,
    )
