"""Typed models for trend time-series analysis and classification."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal

Momentum = Literal[
    "emerging",
    "growing",
    "stable",
    "declining",
    "insufficient_data",
]

QualityStatus = Literal[
    "live",
    "seeded_fallback",
    "failed",
    "insufficient",
]

Direction = Literal["up", "down", "flat", "unknown"]
Confidence = Literal["high", "moderate", "low", "unavailable"]


@dataclass(frozen=True, slots=True)
class TrendObservation:
    """One timestamped Google Trends interest observation."""

    timestamp: datetime
    interest: float


@dataclass(frozen=True, slots=True)
class TrendThresholds:
    """Configurable thresholds for deterministic momentum classification."""

    min_observations: int = 4
    min_absolute_change: float = 8.0
    min_percentage_change: float = 20.0
    emerging_baseline_max: float = 20.0
    emerging_min_absolute_change: float = 10.0
    emerging_min_recent_average: float = 30.0
    zero_baseline_emerging_min_recent: float = 15.0

    def __post_init__(self) -> None:
        """Reject invalid classification configuration."""
        if (
            isinstance(self.min_observations, bool)
            or not isinstance(self.min_observations, int)
            or self.min_observations < 4
        ):
            raise ValueError("min_observations must be an integer of at least 4")

        bounded_values = {
            "emerging_baseline_max": self.emerging_baseline_max,
            "emerging_min_recent_average": self.emerging_min_recent_average,
            "zero_baseline_emerging_min_recent": (self.zero_baseline_emerging_min_recent),
            "min_absolute_change": self.min_absolute_change,
            "emerging_min_absolute_change": self.emerging_min_absolute_change,
        }

        for name, value in bounded_values.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0 <= value <= 100
            ):
                raise ValueError(f"{name} must be a finite number between 0 and 100")

        if (
            isinstance(self.min_percentage_change, bool)
            or not isinstance(self.min_percentage_change, (int, float))
            or not math.isfinite(self.min_percentage_change)
            or self.min_percentage_change < 0
        ):
            raise ValueError("min_percentage_change must be a finite non-negative number")


@dataclass(frozen=True, slots=True)
class TrendDataQuality:
    """Quality measurements for a normalized observation series."""

    observation_count: int
    expected_observation_count: int
    missing_observation_count: int
    coverage: float
    interval_regularity: float
    score: float
    irregular_intervals: bool


@dataclass(frozen=True, slots=True)
class TrendIndicators:
    """Calculated statistical indicators for a normalized time series."""

    observation_count: int
    first_timestamp: str | None
    last_timestamp: str | None
    early_average: float | None
    recent_average: float | None
    absolute_change: float | None
    percentage_change: float | None
    volatility: float | None
    direction: Direction
    baseline_zero: bool = False
    slope_per_day: float | None = None
    directional_consistency: float | None = None
    acceleration_per_day: float | None = None
    peak_interest: float | None = None
    peak_timestamp: str | None = None
    trough_interest: float | None = None
    trough_timestamp: str | None = None
    data_quality: TrendDataQuality | None = None


@dataclass(frozen=True, slots=True)
class TrendClassification:
    """Complete, deterministic trend classification result."""

    query: str
    source: str
    momentum: Momentum
    quality_status: QualityStatus
    confidence: Confidence
    indicators: TrendIndicators
    reasons: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    fallback_used: bool = False
    cache_hit: bool = False
    classified_at: str | None = None
    classification_version: str = "2.0"
    data_quality_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the result into a JSON-compatible dictionary."""
        return asdict(self)
