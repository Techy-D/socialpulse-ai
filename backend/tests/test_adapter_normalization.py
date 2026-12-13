import pytest

from app.adapters.normalization import (
    normalize_comment,
    normalize_metrics,
    normalize_post,
)


def test_normalize_instagram_post():
    post = {"id": "ig1", "platform": "Instagram", "content": "Hello"}
    result = normalize_post(post)

    assert result["platform"] == "instagram"
    assert result["content"] == "Hello"
    assert result["published_at"] is None
    assert post["platform"] == "Instagram"


def test_normalize_youtube_post():
    post = {
        "id": "yt1",
        "platform": "youtube",
        "title": "Video title",
        "description": "Video description",
        "url": "https://youtube.com/watch?v=yt1",
    }
    result = normalize_post(post)

    assert result["content"] == "Video title"
    assert result["title"] == "Video title"
    assert result["description"] == "Video description"
    assert result["url"] == post["url"]


def test_normalize_metrics_fills_unavailable_fields():
    result = normalize_metrics("yt1", {"views": 100, "likes": None})

    assert result == {
        "post_id": "yt1",
        "views": 100,
        "likes": None,
        "comments": None,
        "shares": None,
        "reach": None,
        "impressions": None,
    }


def test_normalize_comment_from_mock_data():
    comment = {
        "id": "c1",
        "post_id": "ig1",
        "content": "Nice post",
        "feedback_created_at": "2026-12-01T10:00:00Z",
    }
    result = normalize_comment(comment)

    assert result["text"] == "Nice post"
    assert result["content"] == "Nice post"
    assert result["published_at"] == comment["feedback_created_at"]
    assert result["sentiment"] is None


def test_normalize_youtube_comment():
    comment = {
        "id": "c2",
        "post_id": "yt1",
        "text": "Great video",
        "author_name": "Alice",
    }
    result = normalize_comment(comment)

    assert result["text"] == "Great video"
    assert result["content"] == "Great video"
    assert result["author_name"] == "Alice"
    assert result["sentiment"] is None


def test_normalization_does_not_modify_original_comment():
    comment = {"id": "c3", "content": "Original"}
    normalize_comment(comment)

    assert "text" not in comment
    assert "sentiment" not in comment
import asyncio

from scripts.mock_data import generate_demo_data

from app.adapters.mock.instagram import InstagramMockAdapter
from app.adapters.mock.linkedin import LinkedInMockAdapter
from app.adapters.normalized import NormalizedPlatformAdapter


@pytest.fixture
def normalized_demo_tables():
    data = generate_demo_data(
        "ed77374d-17f1-4c75-b2dd-7c1ecb418b95",
        ("Northstar Organics", "UrbanNest Living"),
    )
    return data["tables"]


@pytest.mark.parametrize(
    "adapter_class, platform",
    [
        (InstagramMockAdapter, "instagram"),
        (LinkedInMockAdapter, "linkedin"),
    ],
)
def test_normalized_adapter_returns_common_post_shape(
    normalized_demo_tables,
    adapter_class,
    platform,
):
    adapter = NormalizedPlatformAdapter(adapter_class(normalized_demo_tables))
    posts = asyncio.run(adapter.fetch_posts("mock-token", limit=2))

    assert posts
    assert all(post["platform"] == platform for post in posts)
    assert all("content" in post for post in posts)
    assert all("published_at" in post for post in posts)


@pytest.mark.parametrize(
    "adapter_class",
    [InstagramMockAdapter, LinkedInMockAdapter],
)
def test_normalized_adapter_returns_common_metrics_shape(
    normalized_demo_tables,
    adapter_class,
):
    adapter = NormalizedPlatformAdapter(adapter_class(normalized_demo_tables))
    posts = asyncio.run(adapter.fetch_posts("mock-token", limit=1))
    post_id = posts[0]["id"]

    metrics = asyncio.run(adapter.fetch_metrics("mock-token", [post_id]))

    assert post_id in metrics
    assert metrics[post_id]["post_id"] == post_id
    for field in ("views", "likes", "comments", "shares", "reach", "impressions"):
        assert field in metrics[post_id]


@pytest.mark.parametrize(
    "adapter_class",
    [InstagramMockAdapter, LinkedInMockAdapter],
)
def test_normalized_adapter_returns_common_comment_shape(
    normalized_demo_tables,
    adapter_class,
):
    adapter = NormalizedPlatformAdapter(adapter_class(normalized_demo_tables))
    posts = asyncio.run(adapter.fetch_posts("mock-token", limit=1))
    comments = asyncio.run(
        adapter.fetch_comments("mock-token", posts[0]["id"], limit=2)
    )

    assert comments
    assert all("text" in comment for comment in comments)
    assert all("content" in comment for comment in comments)
    assert all("author_name" in comment for comment in comments)
    assert all("published_at" in comment for comment in comments)
    assert all("sentiment" in comment for comment in comments)


def test_normalized_adapter_preserves_mock_publish_behavior(normalized_demo_tables):
    adapter = NormalizedPlatformAdapter(
        InstagramMockAdapter(normalized_demo_tables)
    )
    result = asyncio.run(
        adapter.publish("mock-token", {"content": "Integration test"})
    )

    assert result["is_mock"] is True
    assert result["status"] == "simulated"
