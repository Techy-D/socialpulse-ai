from app.analytics.post_diagnosis import diagnose_post


def _post(post_id, views, likes):
    return {
        "id": post_id,
        "account_id": "account-1",
        "platform": "youtube",
        "format": "video",
        "topic": "education",
        "time_bucket": "evening",
        "views": views,
        "reach": views,
        "impressions": views,
        "likes": likes,
        "comments": 10,
        "shares": 5,
    }


def test_diagnosis_returns_all_six_required_fields():
    comparable_posts = [
        _post("post-1", 100, 10),
        _post("post-2", 200, 20),
    ]
    target = _post("post-3", 300, 30)

    result = diagnose_post(target, comparable_posts)

    assert set(result) == {
        "observed_performance",
        "benchmark",
        "explaining_factors",
        "evidence",
        "corrective_actions",
        "confidence_indicator",
    }


def test_diagnosis_calculates_comparable_group_benchmark():
    comparable_posts = [
        _post("post-1", 100, 10),
        _post("post-2", 200, 20),
        _post("post-4", 250, 25),
    ]
    target = _post("post-3", 300, 30)

    result = diagnose_post(target, comparable_posts)

    assert result["benchmark"]["status"] == "ok"
    assert result["benchmark"]["sample_size"] == 3
    assert result["benchmark"]["metrics"]["views"]["mean"] == (100 + 200 + 250) / 3
    assert result["observed_performance"]["views"] == 300
    assert result["confidence_indicator"] == "moderate"


def test_diagnosis_handles_insufficient_comparable_data():
    target = _post("post-1", 100, 10)
    comparable_posts = [_post("post-2", 200, 20)]

    result = diagnose_post(target, comparable_posts)

    assert result["benchmark"]["status"] == "insufficient_data"
    assert result["evidence"] == []
    assert result["confidence_indicator"] == "low"
    assert result["corrective_actions"]


def test_diagnosis_handles_empty_comparable_posts():
    target = _post("post-1", 100, 10)

    result = diagnose_post(target, [])

    assert result["benchmark"]["status"] == "insufficient_data"
    assert result["confidence_indicator"] == "low"
    assert result["corrective_actions"]
