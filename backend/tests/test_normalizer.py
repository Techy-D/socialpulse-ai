from app.analytics.normalizer import normalize_metrics


def test_normalize_youtube_metrics():
    result = normalize_metrics(
        "youtube",
        "video123",
        {
            "views": 1000,
            "likes": 100,
            "comments": 20,
        },
    )

    assert result.platform == "youtube"
    assert result.platform_post_id == "video123"
    assert result.views == 1000
    assert result.likes == 100
    assert result.comments == 20


def test_normalize_alternative_metric_names():
    result = normalize_metrics(
        "instagram",
        "post456",
        {
            "view_count": 500,
            "like_count": 50,
            "comment_count": 10,
        },
    )

    assert result.views == 500
    assert result.likes == 50
    assert result.comments == 10


def test_missing_metrics():
    result = normalize_metrics("youtube", "video789", {})

    assert result.views is None
    assert result.likes is None
    assert result.comments is None


def test_metrics_to_dict():
    result = normalize_metrics("youtube", "video123", {"views": 100})

    data = result.to_dict()

    assert data["platform"] == "youtube"
    assert data["views"] == 100
    assert data["likes"] is None
