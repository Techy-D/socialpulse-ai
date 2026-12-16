"""Scenario-based evaluation for the trend classification engine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.nlp.trend_classifier import classify_trend
from app.nlp.trend_models import Momentum, TrendThresholds

SUPPORTED_LABELS: tuple[Momentum, ...] = (
    "emerging",
    "growing",
    "stable",
    "declining",
    "insufficient_data",
)


def _safe_ratio(numerator: int, denominator: int) -> float:
    """Return zero instead of dividing by zero."""
    return numerator / denominator if denominator else 0.0


def evaluate_scenarios(
    scenarios: Sequence[Mapping[str, Any]],
    thresholds: TrendThresholds | None = None,
) -> dict[str, Any]:
    """Evaluate classifier predictions against labelled collection scenarios.

    Each scenario must contain:
    - expected_momentum: one of the supported classification labels
    - collection: a collector-shaped mapping accepted by classify_trend

    Optional scenario identifiers are included in the per-scenario results.
    """
    confusion = {
        actual: {predicted: 0 for predicted in SUPPORTED_LABELS} for actual in SUPPORTED_LABELS
    }
    results: list[dict[str, Any]] = []

    for index, scenario in enumerate(scenarios):
        if not isinstance(scenario, Mapping):
            raise TypeError(f"scenario at index {index} must be a mapping")

        expected = scenario.get("expected_momentum")
        collection = scenario.get("collection")

        if expected not in SUPPORTED_LABELS:
            raise ValueError(f"scenario at index {index} has an unsupported expected_momentum")

        if not isinstance(collection, Mapping):
            raise TypeError(f"scenario at index {index} must contain a collection mapping")

        classification = classify_trend(collection, thresholds)
        predicted = classification.momentum
        confusion[expected][predicted] += 1

        results.append(
            {
                "scenario_id": scenario.get("id", str(index + 1)),
                "expected": expected,
                "predicted": predicted,
                "correct": expected == predicted,
                "confidence": classification.confidence,
                "quality_status": classification.quality_status,
            }
        )

    total = len(results)
    correct = sum(item["correct"] for item in results)
    per_class: dict[str, dict[str, float | int]] = {}

    precision_values: list[float] = []
    recall_values: list[float] = []
    f1_values: list[float] = []

    for label in SUPPORTED_LABELS:
        true_positive = confusion[label][label]
        false_positive = sum(
            confusion[actual][label] for actual in SUPPORTED_LABELS if actual != label
        )
        false_negative = sum(
            confusion[label][predicted] for predicted in SUPPORTED_LABELS if predicted != label
        )
        support = sum(confusion[label].values())

        precision = _safe_ratio(
            true_positive,
            true_positive + false_positive,
        )
        recall = _safe_ratio(
            true_positive,
            true_positive + false_negative,
        )
        f1 = _safe_ratio(
            2 * precision * recall,
            precision + recall,
        )

        per_class[label] = {
            "support": support,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
        }

        if support:
            precision_values.append(precision)
            recall_values.append(recall)
            f1_values.append(f1)

    return {
        "scenario_count": total,
        "correct_count": correct,
        "accuracy": round(_safe_ratio(correct, total), 4),
        "macro_precision": round(
            _safe_ratio(
                sum(precision_values),
                len(precision_values),
            ),
            4,
        ),
        "macro_recall": round(
            _safe_ratio(
                sum(recall_values),
                len(recall_values),
            ),
            4,
        ),
        "macro_f1": round(
            _safe_ratio(
                sum(f1_values),
                len(f1_values),
            ),
            4,
        ),
        "confusion_matrix": confusion,
        "per_class": per_class,
        "results": results,
    }
