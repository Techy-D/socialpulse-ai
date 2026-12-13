"""Tests for the real Instagram Graph API adapter."""

import asyncio

import httpx
import pytest

from app.adapters.errors import (
    AdapterAuthError,
    AdapterPermissionError,
    UnsupportedOperationError,
)
from app.adapters.instagram import InstagramAdapter
from app.adapters.normalized import NormalizedPlatformAdapter

ACCOUNT_ID = "17841479844180640"


def make_adapter(handler):
    return InstagramAdapter(
        ACCOUNT_ID,
        transport=httpx.MockTransport(handler),
        api_base="https://graph.facebook.com/v27.0",
    )


def test_fetch_posts_normalizes_real_api_payload():
    def handler(request):
        assert request.url.path.endswith(f"/{ACCOUNT_ID}/media")
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "post-1",
                        "caption": "Hello Instagram",
                        "media_type": "IMAGE",
                        "permalink": "https://instagram.com/p/example/",
                        "timestamp": "2026-12-13T10:00:00+0000",
                        "username": "example",
                    }
                ]
            },
        )

    adapter = make_adapter(handler)
    posts = asyncio.run(adapter.fetch_posts("test-token"))

    assert len(posts) == 1
    assert posts[0]["id"] == "post-1"
    assert posts[0]["platform"] == "instagram"
    assert posts[0]["content"] == "Hello Instagram"
    assert posts[0]["media_type"] == "IMAGE"


def test_fetch_posts_empty_account_returns_empty_list():
    def handler(request):
        return httpx.Response(200, json={"data": []})

    adapter = make_adapter(handler)
    assert asyncio.run(adapter.fetch_posts("test-token")) == []


def test_fetch_posts_respects_limit():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "one", "caption": "One"},
                    {"id": "two", "caption": "Two"},
                ]
            },
        )

    adapter = make_adapter(handler)
    posts = asyncio.run(adapter.fetch_posts("test-token", limit=1))
    assert len(posts) == 1


def test_fetch_comments_normalizes_api_payload():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "comment-1",
                        "text": "Nice!",
                        "username": "commenter",
                        "timestamp": "2026-12-13T10:00:00+0000",
                        "like_count": 2,
                    }
                ]
            },
        )

    adapter = make_adapter(handler)
    comments = asyncio.run(
        adapter.fetch_comments("test-token", "post-1")
    )

    assert comments[0]["text"] == "Nice!"
    assert comments[0]["post_id"] == "post-1"
    assert comments[0]["author_name"] == "commenter"


def test_invalid_token_raises_auth_error():
    def handler(request):
        return httpx.Response(
            401,
            json={"error": {"message": "Invalid token", "code": 190}},
        )

    adapter = make_adapter(handler)
    with pytest.raises(AdapterAuthError):
        asyncio.run(adapter.fetch_posts("bad-token"))


def test_missing_permission_raises_permission_error():
    def handler(request):
        return httpx.Response(403, json={"error": {"message": "Forbidden"}})

    adapter = make_adapter(handler)
    with pytest.raises(AdapterPermissionError):
        asyncio.run(adapter.fetch_posts("test-token"))


def test_metrics_and_publishing_are_explicitly_unsupported():
    adapter = make_adapter(
        lambda request: httpx.Response(200, json={"data": []})
    )

    with pytest.raises(UnsupportedOperationError):
        asyncio.run(adapter.fetch_metrics("test-token", ["post-1"]))

    with pytest.raises(UnsupportedOperationError):
        asyncio.run(adapter.publish("test-token", {"content": "Hello"}))


def test_normalized_real_instagram_posts():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "post-2",
                        "caption": "Normalized content",
                        "media_type": "IMAGE",
                    }
                ]
            },
        )

    adapter = NormalizedPlatformAdapter(make_adapter(handler))
    posts = asyncio.run(adapter.fetch_posts("test-token"))

    assert posts[0]["platform"] == "instagram"
    assert posts[0]["content"] == "Normalized content"
    assert "published_at" in posts[0]
