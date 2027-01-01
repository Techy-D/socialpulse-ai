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


def test_youtube_adapter_metrics_use_common_schema():
    # This matches the metric fields returned by YouTubeAdapter.
    youtube_metrics = {
        "views": 1000,
        "likes": 100,
        "comments": 20,
    }

    result = normalize_metrics(
        "youtube",
        "video123",
        youtube_metrics,
    )

    assert result.platform == "youtube"
    assert result.platform_post_id == "video123"
    assert result.views == 1000
    assert result.likes == 100
    assert result.comments == 20
    assert result.reach is None
    assert result.impressions is None
    assert result.shares is None


def test_mock_platform_metrics_use_common_schema():
    # Mock data uses alternative platform-specific field names.
    mock_metrics = {
        "view_count": 500,
        "like_count": 50,
        "comment_count": 10,
        "share_count": 5,
        "reach_count": 400,
        "impression_count": 700,
    }

    result = normalize_metrics(
        "mock",
        "post456",
        mock_metrics,
    )

    assert result.platform == "mock"
    assert result.platform_post_id == "post456"
    assert result.views == 500
    assert result.likes == 50
    assert result.comments == 10
    assert result.shares == 5
    assert result.reach == 400
    assert result.impressions == 700


def test_youtube_and_mock_produce_same_model_structure():
    youtube_result = normalize_metrics(
        "youtube",
        "video123",
        {
            "views": 1000,
            "likes": 100,
            "comments": 20,
        },
    )

    mock_result = normalize_metrics(
        "mock",
        "post456",
        {
            "view_count": 500,
            "like_count": 50,
            "comment_count": 10,
        },
    )

    assert type(youtube_result) is type(mock_result)

    assert set(youtube_result.to_dict().keys()) == set(mock_result.to_dict().keys())


def test_invalid_counts_are_not_promoted_to_measured_values():
    result = normalize_metrics(
        "youtube", "video", {"views": True, "likes": 1.5, "comments": -1, "shares": "0"}
    )
    assert result.views is None
    assert result.likes is None
    assert result.comments is None
    assert result.shares == 0
