"""Pure-Python evaluation metrics for sentiment label predictions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TypedDict

LABEL_ORDER = ("negative", "neutral", "positive")


class ClassMetrics(TypedDict):
    """Precision, recall, and F1-score for one sentiment class."""

    precision: float
    recall: float
    f1_score: float


class EvaluationResult(TypedDict):
    """Aggregate sentiment metrics and a confusion matrix."""

    accuracy: float
    labels: tuple[str, str, str]
    confusion_matrix: list[list[int]]
    per_class: dict[str, ClassMetrics]


def evaluate_sentiment(
    actual_labels: Sequence[str], predicted_labels: Sequence[str]
) -> EvaluationResult:
    """Compare verified labels with predictions and return standard metrics.

    Inputs must be non-empty sequences containing only ``negative``, ``neutral``,
    or ``positive`` labels. The confusion matrix uses ``LABEL_ORDER`` for both
    axes: rows are actual labels and columns are predicted labels. The result
    contains overall accuracy, the ordered labels, the matrix, and per-class
    precision, recall, and F1-score. Metrics with a zero denominator are 0.0.
    """
    if len(actual_labels) != len(predicted_labels):
        raise ValueError("actual_labels and predicted_labels must have equal lengths")
    if not actual_labels:
        raise ValueError("actual_labels and predicted_labels must not be empty")

    matrix = [[0 for _ in LABEL_ORDER] for _ in LABEL_ORDER]
    label_indexes = {label: index for index, label in enumerate(LABEL_ORDER)}

    for actual, predicted in zip(actual_labels, predicted_labels):
        if actual not in label_indexes:
            raise ValueError(f"Unsupported actual sentiment label: {actual!r}")
        if predicted not in label_indexes:
            raise ValueError(f"Unsupported predicted sentiment label: {predicted!r}")
        matrix[label_indexes[actual]][label_indexes[predicted]] += 1

    total = len(actual_labels)
    correct = sum(matrix[index][index] for index in range(len(LABEL_ORDER)))
    per_class: dict[str, ClassMetrics] = {}

    for index, label in enumerate(LABEL_ORDER):
        true_positive = matrix[index][index]
        false_positive = sum(row[index] for row in matrix) - true_positive
        false_negative = sum(matrix[index]) - true_positive
        precision = (
            true_positive / (true_positive + false_positive)
            if true_positive + false_positive
            else 0.0
        )
        recall = (
            true_positive / (true_positive + false_negative)
            if true_positive + false_negative
            else 0.0
        )
        f1_score = (
            2 * precision * recall / (precision + recall)
            if precision + recall
            else 0.0
        )
        per_class[label] = {
            "precision": precision,
            "recall": recall,
            "f1_score": f1_score,
        }

    return {
        "accuracy": correct / total,
        "labels": LABEL_ORDER,
        "confusion_matrix": matrix,
        "per_class": per_class,
    }
