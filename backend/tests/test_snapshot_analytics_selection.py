"""Regression coverage for shared analytics snapshot selection and reporting."""

from app.analytics.dashboard_overview import build_post_metrics, summarize_metric_totals
from app.analytics.metric_snapshot import build_metric_snapshot
from app.analytics.post_diagnosis import diagnose_post
from app.analytics.posting_time_analysis import parse_metric_snapshot, select_latest_snapshot
from app.analytics.product_campaign_performance import build_performance_result


def measured(at, **values):
    return {"recorded_at": at, "metric_snapshot": build_metric_snapshot(values)}


def post(snapshots):
    return {
        "id": "post-1", "status": "published", "platform": "youtube",
        "published_at": "2026-01-01T09:00:00Z", "post_metrics": snapshots,
    }


def test_latest_success_is_not_displaced_by_unknown_or_provider_error():
    valid = measured("2026-01-01T10:00:00Z", views=0, likes=2)
    unknown = {"recorded_at": "2026-01-02T10:00:00Z", "views": 999}
    failed = {"recorded_at": "2026-01-03T10:00:00Z",
              "metric_snapshot": build_metric_snapshot(None, status="provider_error")}
    assert parse_metric_snapshot(unknown).status == "unknown"
    assert parse_metric_snapshot(failed).status == "provider_error"
    for rows in ([valid, unknown, failed], [failed, unknown, valid]):
        snapshot = select_latest_snapshot(rows)
        assert snapshot.views == 0
        assert snapshot.likes == 2
        assert snapshot.comments is None
    assert select_latest_snapshot([unknown, failed]) is None


def test_invalid_metadata_and_values_cannot_displace_valid_snapshot():
    valid = measured("2026-01-01T10:00:00Z", views=5)
    malformed = {"recorded_at": "2026-01-02T10:00:00Z",
                 "metric_snapshot": {"status": "success", "values": [], "availability": {}}}
    invalid = {"recorded_at": "2026-01-03T10:00:00Z",
               "metric_snapshot": {"status": "success", "values": {"views": -1},
                                   "availability": {"views": "available"}}}
    assert parse_metric_snapshot(malformed) is None
    assert parse_metric_snapshot(invalid) is None
    assert select_latest_snapshot([malformed, invalid, valid]).views == 5


def test_latest_success_with_no_measurements_does_not_fall_back():
    old = measured("2026-01-01T10:00:00Z", views=5)
    unavailable = measured("2026-01-02T10:00:00Z")
    assert select_latest_snapshot([old, unavailable]).views is None


def test_dashboard_and_product_use_metadata_not_legacy_placeholders():
    snapshot = measured("2026-01-01T10:00:00Z", views=0, likes=4)
    snapshot.update(views=123, likes=99, comments=0)
    row = post([snapshot])
    totals = summarize_metric_totals(build_post_metrics([row]))
    assert (totals["views"].total, totals["views"].reporting_posts) == (0, 1)
    assert (totals["likes"].total, totals["likes"].reporting_posts) == (4, 1)
    assert (totals["comments"].total, totals["comments"].reporting_posts) == (None, 0)
    result = build_performance_result(subject_type="product", subject="Camera",
                                      subject_id="p", posts=[row])
    assert result["metrics"]["views"]["total"] == 0
    assert result["metrics"]["comments"]["total"] is None


def test_diagnosis_does_not_leak_top_level_values_when_snapshot_is_unknown():
    row = {**post([{"recorded_at": "2026-01-01T10:00:00Z", "views": 900}]), "views": 900}
    result = diagnose_post(row, [])
    assert result["observed_performance"]["views"] is None
