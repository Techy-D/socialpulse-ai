"""Focused tests for sentiment evaluation metrics."""

import pytest

from app.nlp.evaluation import LABEL_ORDER, evaluate_sentiment


def test_correct_predictions_have_full_scores() -> None:
    labels = ["negative", "neutral", "positive"]

    result = evaluate_sentiment(labels, labels)

    assert result["accuracy"] == 1.0
    assert result["labels"] == LABEL_ORDER
    assert result["confusion_matrix"] == [
        [1, 0, 0],
        [0, 1, 0],
        [0, 0, 1],
    ]
    assert all(
        scores == {"precision": 1.0, "recall": 1.0, "f1_score": 1.0}
        for scores in result["per_class"].values()
    )


def test_incorrect_predictions_produce_expected_metrics() -> None:
    result = evaluate_sentiment(
        ["negative", "negative", "neutral", "positive"],
        ["negative", "neutral", "neutral", "negative"],
    )

    assert result["accuracy"] == 0.5
    assert result["confusion_matrix"] == [
        [1, 1, 0],
        [0, 1, 0],
        [1, 0, 0],
    ]
    assert result["per_class"]["negative"] == {
        "precision": 0.5,
        "recall": 0.5,
        "f1_score": 0.5,
    }
    assert result["per_class"]["neutral"]["precision"] == 0.5
    assert result["per_class"]["neutral"]["recall"] == 1.0
    assert result["per_class"]["positive"] == {
        "precision": 0.0,
        "recall": 0.0,
        "f1_score": 0.0,
    }


def test_missing_classes_are_scored_without_division_by_zero() -> None:
    result = evaluate_sentiment(["negative", "negative"], ["negative", "neutral"])

    assert result["accuracy"] == 0.5
    assert result["per_class"]["positive"] == {
        "precision": 0.0,
        "recall": 0.0,
        "f1_score": 0.0,
    }


def test_empty_inputs_raise_clear_error() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        evaluate_sentiment([], [])


def test_mismatched_input_lengths_raise_clear_error() -> None:
    with pytest.raises(ValueError, match="must have equal lengths"):
        evaluate_sentiment(["positive"], [])


def test_unsupported_labels_raise_clear_error() -> None:
    with pytest.raises(ValueError, match="Unsupported actual sentiment label"):
        evaluate_sentiment(["mixed"], ["positive"])
