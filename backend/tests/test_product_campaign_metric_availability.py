from app.analytics.product_campaign_performance import build_performance_result

RECORDED_AT = "2026-12-01T00:00:00Z"


def post(snapshot):
    return {"id": "p1", "status": "published", "post_metrics": [{"recorded_at": RECORDED_AT, **snapshot}]}


def result_for(*posts):
    return build_performance_result(
        subject_type="product", subject="Camera", subject_id="product-1", posts=posts
    )


def metadata(status, values, availability):
    return {"status": status, "values": values, "availability": availability}


def test_product_aggregation_preserves_measured_zero():
    snapshot = metadata(
        "success",
        {"views": 0, "likes": 2, "comments": 1, "shares": 0, "reach": 0, "impressions": None},
        {"views": "available", "likes": "available", "comments": "available", "shares": "available", "reach": "available", "impressions": "unavailable"},
    )
    body = result_for(post({"metric_snapshot": snapshot, "views": 0, "likes": 2, "comments": 1, "shares": 0, "reach": 0, "impressions": 0}))
    assert body["metrics"]["views"]["mean"] == 0
    assert body["metrics"]["views"]["total"] == 0
    assert body["metrics"]["impressions"]["mean"] is None


def test_product_aggregation_excludes_partial_unavailable_values():
    snapshot = metadata(
        "success",
        {"views": 100, "likes": 5, "comments": None, "shares": 2, "reach": None, "impressions": None},
        {"views": "available", "likes": "available", "comments": "unavailable", "shares": "available", "reach": "unavailable", "impressions": "unavailable"},
    )
    body = result_for(post({"metric_snapshot": snapshot, "views": 100, "likes": 5, "comments": 0, "shares": 2, "reach": 0, "impressions": 0}))
    assert body["sample_size"] == 1
    assert body["metrics"]["likes"]["total"] == 5
    assert body["metrics"]["comments"]["total"] is None
    assert body["metrics"]["reach"]["mean"] is None


def test_product_aggregation_all_unavailable_reports_null_metrics():
    names = ("views", "likes", "comments", "shares", "reach", "impressions")
    snapshot = metadata("success", {name: None for name in names}, {name: "unavailable" for name in names})
    body = result_for(post({"metric_snapshot": snapshot, **{name: 0 for name in names}}))
    assert body["status"] == "ok"
    assert body["sample_size"] == 1
    assert all(value["mean"] is None and value["total"] is None for value in body["metrics"].values())


def test_product_aggregation_provider_error_is_not_a_measured_zero():
    names = ("views", "likes", "comments", "shares", "reach", "impressions")
    snapshot = metadata("provider_error", {}, {name: "unavailable" for name in names})
    body = result_for(post({"metric_snapshot": snapshot, **{name: 0 for name in names}}))
    assert all(value["mean"] is None for value in body["metrics"].values())


def test_product_aggregation_historical_unknown_does_not_promote_legacy_values():
    body = result_for(post({"views": 100, "likes": 4, "comments": 0, "shares": 1, "reach": 50, "impressions": 0}))
    assert body["metrics"]["views"]["total"] is None
    assert body["metrics"]["likes"]["total"] is None
    assert body["metrics"]["comments"]["total"] is None
    assert body["metrics"]["impressions"]["total"] is None
