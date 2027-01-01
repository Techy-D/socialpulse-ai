
from datetime import UTC

from app.analytics.dashboard_insights import build_dashboard_insights


def make_post(
    post_id,
    post_type,
    views,
    likes,
):
    return {
        "id": post_id,
        "social_account_id": "account-1",
        "platform": "instagram",
        "post_type": post_type,
        "status": "published",
        "published_at": "2026-03-05T10:00:00+00:00",
        "post_metrics": [
            {
                "recorded_at": "2026-03-06T00:00:00+00:00",
                "views": views,
                "likes": likes,
                "comments": 0,
                "shares": 0,
                "metric_snapshot": {
                    "status": "success",
                    "values": {"views": views, "likes": likes, "comments": 0, "shares": 0},
                    "availability": {
                        "views": "available", "likes": "available",
                        "comments": "available", "shares": "available",
                    },
                },
            }
        ],
    }


def test_top_and_bottom_posts_use_engagement_rate():
    rows = [
        make_post("post-1", "image", 100, 10),
        make_post("post-2", "video", 100, 30),
        make_post("post-3", "image", 100, 5),
    ]

    result = build_dashboard_insights(rows, UTC)

    assert result["top_posts"][0]["post_id"] == "post-2"
    assert result["bottom_posts"][0]["post_id"] == "post-3"


def test_format_comparison_groups_post_types():
    rows = [
        make_post("post-1", "image", 100, 10),
        make_post("post-2", "image", 100, 20),
        make_post("post-3", "video", 100, 30),
    ]

    result = build_dashboard_insights(rows, UTC)

    assert result["format_comparison"]["image"]["published_posts"] == 2
    assert result["format_comparison"]["video"]["published_posts"] == 1


def test_account_breakdown_groups_posts_by_account():
    rows = [
        make_post("post-1", "image", 100, 10),
        make_post("post-2", "video", 100, 20),
    ]

    result = build_dashboard_insights(rows, UTC)

    assert result["account_breakdown"]["account-1"]["published_posts"] == 2


def test_sentiment_summary_joins_feedback_to_sentiment():
    feedback = [
        {"id": "feedback-1", "post_id": "post-1"},
        {"id": "feedback-2", "post_id": "post-1"},
        {"id": "feedback-3", "post_id": "post-1"},
    ]
    sentiments = [
        {
            "feedback_id": "feedback-1",
            "sentiment_label": "positive",
            "sentiment_score": 0.9,
        },
        {
            "feedback_id": "feedback-2",
            "sentiment_label": "negative",
            "sentiment_score": -0.8,
        },
    ]

    result = build_dashboard_insights(
        [],
        UTC,
        feedback_rows=feedback,
        sentiment_rows=sentiments,
    )

    assert result["sentiment"]["analyzed_feedback"] == 2
    assert result["sentiment"]["counts"] == {
        "negative": 1,
        "positive": 1,
    }


def test_invalid_snapshots_are_not_ranked():
    row = make_post("invalid-post", "image", 100, -1)

    result = build_dashboard_insights([row], UTC)

    assert result["top_posts"] == []
    assert result["bottom_posts"] == []
