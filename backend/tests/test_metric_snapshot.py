from app.analytics.metric_snapshot import build_metric_snapshot, legacy_metric_columns


def test_real_zero_is_available_while_missing_metrics_are_unavailable():
    snapshot = build_metric_snapshot({"views": 0, "likes": 4, "comments": None})

    assert snapshot["values"]["views"] == 0
    assert snapshot["availability"]["views"] == "available"
    assert snapshot["values"]["comments"] is None
    assert snapshot["availability"]["comments"] == "unavailable"
    assert snapshot["availability"]["shares"] == "unavailable"
    assert legacy_metric_columns(snapshot)["views"] == 0
    assert legacy_metric_columns(snapshot)["comments"] == 0


def test_provider_error_differs_from_valid_snapshot_with_unavailable_fields():
    valid = build_metric_snapshot({"views": None})
    failed = build_metric_snapshot(None, status="provider_error", error_code="provider_request_failed")

    assert valid["status"] == "success"
    assert valid["availability"]["views"] == "unavailable"
    assert failed["status"] == "provider_error"
    assert failed["error_code"] == "provider_request_failed"
    assert all(value == "unavailable" for value in failed["availability"].values())


def test_invalid_counts_are_unavailable_not_coerced_to_zero():
    snapshot = build_metric_snapshot({"views": -1, "likes": True, "comments": "not-a-number"})

    assert all(snapshot["values"][name] is None for name in ("views", "likes", "comments"))
    assert all(snapshot["availability"][name] == "unavailable" for name in ("views", "likes", "comments"))


def test_day10_contract_fixtures_match_production_parsers():
    import json
    from dataclasses import asdict
    from pathlib import Path

    from app.adapters.youtube import _publication_verification
    from app.services.metric_history import _comparisons, present_snapshot

    root = Path(__file__).resolve().parents[2]
    platform = json.loads((root / "fixtures/platform/post_monitoring.json").read_text(encoding="utf-8"))
    for example in platform["publication_verifications"]:
        assert asdict(_publication_verification(example["video"])) == example["verification"]
    snapshots = [present_snapshot(row) for row in platform["stored_snapshots"]]
    assert [s["status"] for s in snapshots] == ["success", "provider_error", "unknown"]
    assert snapshots[0]["values"]["likes"] == 0
    assert snapshots[0]["values"]["comments"] is None
    assert snapshots[2]["values"]["views"] is None
    comparison = json.loads((root / "fixtures/analytics/post_metric_comparison.json").read_text(encoding="utf-8"))
    assert comparison["metrics"] == _comparisons(comparison["latest"]["values"], comparison["previous"]["values"])
    assert comparison["metrics"]["views"]["percent_change"] is None
