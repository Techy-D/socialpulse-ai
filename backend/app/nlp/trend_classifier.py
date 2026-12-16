"""Public interface for Google Trends time-series classification."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from app.nlp.trend_analysis import (
    calculate_indicators,
    normalize_observations,
)
from app.nlp.trend_models import (
    Confidence,
    Momentum,
    QualityStatus,
    TrendClassification,
    TrendIndicators,
    TrendThresholds,
)
from app.nlp.trend_rules import classify_momentum


def _empty_indicators() -> TrendIndicators:
    """Return a consistent empty indicator structure."""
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


def _confidence(
    observation_count: int,
    volatility: float | None,
    fallback_used: bool,
    quality_score: float | None,
) -> Confidence:
    """Assign confidence using sample size, variability, and data quality."""
    if observation_count < 4:
        return "unavailable"

    if fallback_used:
        return "low"

    if quality_score is None or quality_score < 0.70:
        return "low"

    if (
        observation_count >= 12
        and volatility is not None
        and volatility <= 25
        and quality_score >= 0.90
    ):
        return "high"

    if observation_count >= 8 and quality_score >= 0.80:
        return "moderate"

    return "low"


def classify_trend(
    collection: Mapping[str, Any],
    thresholds: TrendThresholds | None = None,
) -> TrendClassification:
    """Classify a Google Trends collector response.

    YouTube search results are excluded because their metadata does not
    constitute a comparable historical interest time series.
    """
    if not isinstance(collection, Mapping):
        raise TypeError("collection must be a mapping")

    source = str(collection.get("source") or "unknown").strip()
    query = str(collection.get("query") or "").strip()
    status = str(collection.get("status") or "unknown").strip().lower()
    fallback_used = collection.get("fallback_used") is True
    cache_hit = collection.get("cache_hit") is True

    warnings: list[str] = []
    reasons: tuple[str, ...] = ()

    def result(
        *,
        momentum: Momentum = "insufficient_data",
        quality_status: QualityStatus = "insufficient",
        confidence: Confidence = "unavailable",
        indicators: TrendIndicators | None = None,
    ) -> TrendClassification:
        selected_indicators = indicators or _empty_indicators()
        quality = selected_indicators.data_quality

        return TrendClassification(
            query=query,
            source=source,
            momentum=momentum,
            quality_status=quality_status,
            confidence=confidence,
            indicators=selected_indicators,
            reasons=reasons,
            warnings=tuple(warnings),
            fallback_used=fallback_used,
            cache_hit=cache_hit,
            classified_at=datetime.now(UTC).isoformat(),
            data_quality_score=quality.score if quality else None,
        )

    if "google" not in source.lower():
        warnings.append("Only Google Trends timestamped interest observations are supported.")
        return result()

    if status == "failed" and not fallback_used:
        warnings.append("Collection failed and no fallback data is available.")
        return result(quality_status="failed")

    if status not in {"checked", "success", "ok", "failed"}:
        warnings.append(f"Unsupported collection status: {status}.")
        return result()

    records = collection.get("data")

    if not isinstance(records, list):
        warnings.append("Collector data must be a list of observations.")
        return result()

    if fallback_used:
        warnings.append("Classification uses seeded fallback data, not live observations.")
        quality_status: QualityStatus = "seeded_fallback"
    else:
        quality_status = "live"

    try:
        observations, normalization_warnings = normalize_observations(records)
    except (TypeError, ValueError) as exc:
        warnings.append(f"Observation validation failed: {exc}")
        return result(quality_status=quality_status)

    warnings.extend(normalization_warnings)

    indicators = calculate_indicators(observations)
    quality = indicators.data_quality

    if quality is not None:
        if quality.missing_observation_count:
            warnings.append(
                f"Estimated missing observation periods: {quality.missing_observation_count}."
            )
        if quality.coverage < 0.80:
            warnings.append("Observation coverage is below 80 percent.")
        if quality.interval_regularity < 0.70:
            warnings.append("Observation intervals have low regularity.")

    momentum, reasons = classify_momentum(indicators, thresholds)

    if momentum == "insufficient_data":
        warnings.append("The available observations are insufficient for classification.")
        return result(
            quality_status=quality_status,
            indicators=indicators,
        )

    confidence = _confidence(
        indicators.observation_count,
        indicators.volatility,
        fallback_used,
        quality.score if quality else None,
    )

    if confidence == "low":
        warnings.append(
            "Classification confidence is limited by sample size, fallback use, "
            "variability, or observation quality."
        )

    return result(
        momentum=cast(Momentum, momentum),
        quality_status=quality_status,
        confidence=confidence,
        indicators=indicators,
    )
