"""Tests for scenario-based trend classifier evaluation."""

import pytest

from app.nlp.trend_evaluation import evaluate_scenarios
from app.nlp.trend_models import TrendThresholds


def _collection(values: list[float]) -> dict:
    return {
        "source": "google_trends",
        "query": "test keyword",
        "status": "checked",
        "fallback_used": False,
        "cache_hit": False,
        "data": [
            {
                "timestamp": f"2026-01-{index * 7 + 1:02d}T00:00:00+00:00",
                "interest": value,
            }
            for index, value in enumerate(values)
        ],
    }


def test_evaluates_correctly_labelled_scenario() -> None:
    result = evaluate_scenarios(
        [
            {
                "id": "stable-series",
                "expected_momentum": "stable",
                "collection": _collection([40, 41, 40, 41]),
            }
        ]
    )

    assert result["scenario_count"] == 1
    assert result["correct_count"] == 1
    assert result["accuracy"] == 1.0
    assert result["results"][0]["correct"] is True


def test_reports_classification_metrics() -> None:
    result = evaluate_scenarios(
        [
            {
                "expected_momentum": "stable",
                "collection": _collection([40, 41, 40, 41]),
            },
            {
                "expected_momentum": "growing",
                "collection": _collection([40, 40, 60, 60]),
            },
        ]
    )

    assert result["scenario_count"] == 2
    assert result["accuracy"] == 1.0
    assert result["per_class"]["stable"]["support"] == 1
    assert result["per_class"]["growing"]["support"] == 1


def test_custom_thresholds_change_classification() -> None:
    result = evaluate_scenarios(
        [
            {
                "expected_momentum": "stable",
                "collection": _collection([40, 40, 60, 60]),
            }
        ],
        TrendThresholds(min_absolute_change=100.0),
    )

    assert result["results"][0]["predicted"] == "stable"
    assert result["accuracy"] == 1.0


def test_rejects_unknown_expected_label() -> None:
    with pytest.raises(ValueError, match="unsupported expected_momentum"):
        evaluate_scenarios(
            [
                {
                    "expected_momentum": "explosive",
                    "collection": _collection([10, 20, 30, 40]),
                }
            ]
        )


def test_rejects_scenario_without_collection() -> None:
    with pytest.raises(TypeError, match="collection mapping"):
        evaluate_scenarios([{"expected_momentum": "stable"}])


def test_empty_evaluation_returns_zero_metrics() -> None:
    result = evaluate_scenarios([])

    assert result["scenario_count"] == 0
    assert result["accuracy"] == 0.0
    assert result["macro_f1"] == 0.0


def test_evaluates_committed_scenario_fixture() -> None:
    import json
    from pathlib import Path

    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "nlp"
        / "trend_classification_evaluation.json"
    )
    scenarios = json.loads(fixture_path.read_text(encoding="utf-8"))

    result = evaluate_scenarios(scenarios)

    assert result["scenario_count"] == 6
    assert result["correct_count"] == 6
    assert result["accuracy"] == 1.0
    assert result["macro_f1"] == 1.0
