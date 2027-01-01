import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from app.adapters.base import PlatformAdapter
from app.adapters.errors import (
    AdapterAuthError,
    AdapterError,
    AdapterPermissionError,
    AdapterRateLimitError,
    UnsupportedOperationError,
)
from app.adapters.normalized import NormalizedPlatformAdapter
from app.adapters.youtube import YouTubeAdapter

TOKEN = "test-access-token"
CHANNEL = {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU123"}}}]}


def _mock_http(monkeypatch, routes):
    """Route requests by the last path segment; returns the list of calls made."""
    calls = []

    def handler(request):
        calls.append(request)
        route_name = request.url.path.rsplit("/", 1)[-1]
        if route_name == "videos" and route_name not in routes:
            items = [
                {
                    "id": video_id,
                    "snippet": {
                        "title": f"Title {video_id}",
                        "description": "desc",
                        "publishedAt": "2026-01-01T00:00:00Z",
                    },
                    "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                }
                for video_id in request.url.params.get("id", "").split(",")
                if video_id
            ]
            return httpx.Response(200, json={"items": items})
        return routes[route_name](request)

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return calls


def _json(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


def _calls_to(calls, name):
    return [c for c in calls if c.url.path.endswith(f"/{name}")]


def _google_error(status, reason):
    return {"error": {"code": status, "errors": [{"reason": reason}]}}


def _playlist_item(video_id, published="2026-01-01T00:00:00Z"):
    details = {"videoId": video_id}
    if published:
        details["videoPublishedAt"] = published
    return {
        "snippet": {"title": f"Title {video_id}", "description": "desc"},
        "contentDetails": details,
    }


def _thread(comment_id, text="hello"):
    return {
        "id": comment_id,
        "snippet": {
            "totalReplyCount": 2,
            "topLevelComment": {
                "snippet": {
                    "authorDisplayName": "Alice",
                    "authorChannelId": {"value": "UCalice"},
                    "textDisplay": text,
                    "likeCount": 3,
                    "publishedAt": "2026-01-01T00:00:00Z",
                }
            },
        },
    }


def test_adapter_implements_platform_interface():
    adapter = YouTubeAdapter()
    assert isinstance(adapter, PlatformAdapter)
    assert adapter.platform == "youtube"


def test_publish_is_unsupported():
    with pytest.raises(UnsupportedOperationError):
        asyncio.run(YouTubeAdapter().publish(TOKEN, {"title": "x"}))


def test_permission_error_is_not_an_auth_error():
    # Callers refresh tokens on AdapterAuthError only; this must never match.
    assert issubclass(AdapterPermissionError, AdapterError)
    assert not issubclass(AdapterPermissionError, AdapterAuthError)
    assert not issubclass(AdapterAuthError, AdapterPermissionError)
    assert not issubclass(AdapterRateLimitError, AdapterAuthError)


def test_fetch_posts_paginates_and_sends_bearer_token(monkeypatch):
    def playlist(request):
        if request.url.params.get("pageToken") == "p2":
            return httpx.Response(200, json={"items": [_playlist_item("v3")]})
        return httpx.Response(
            200,
            json={
                "items": [_playlist_item("v1"), _playlist_item("v2")],
                "nextPageToken": "p2",
            },
        )

    calls = _mock_http(monkeypatch, {"channels": _json(CHANNEL), "playlistItems": playlist})

    posts = asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))

    assert [p["id"] for p in posts] == ["v1", "v2", "v3"]
    assert posts[0]["url"] == "https://www.youtube.com/watch?v=v1"
    assert len(_calls_to(calls, "playlistItems")) == 2
    assert all(c.headers["Authorization"] == f"Bearer {TOKEN}" for c in calls)
    assert _calls_to(calls, "playlistItems")[0].url.params["playlistId"] == "UU123"


def test_fetch_posts_respects_limit(monkeypatch):
    items = [_playlist_item("v1"), _playlist_item("v2"), _playlist_item("v3")]
    calls = _mock_http(
        monkeypatch,
        {"channels": _json(CHANNEL), "playlistItems": _json({"items": items})},
    )

    posts = asyncio.run(YouTubeAdapter().fetch_posts(TOKEN, limit=2))

    assert [p["id"] for p in posts] == ["v1", "v2"]
    assert _calls_to(calls, "playlistItems")[0].url.params["maxResults"] == "2"


def test_fetch_posts_stops_at_since(monkeypatch):
    items = [
        _playlist_item("v1", "2026-03-01T00:00:00Z"),
        _playlist_item("v2", "2026-02-01T00:00:00Z"),
        _playlist_item("v3", "2025-12-01T00:00:00Z"),
    ]
    def videos(request):
        dates = {
            "v1": "2026-03-01T00:00:00Z",
            "v2": "2026-02-01T00:00:00Z",
            "v3": "2025-12-01T00:00:00Z",
        }
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": video_id,
                        "snippet": {
                            "title": f"Title {video_id}",
                            "description": "desc",
                            "publishedAt": dates[video_id],
                        },
                        "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                    }
                    for video_id in request.url.params.get("id", "").split(",")
                ]
            },
        )

    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": items}),
            "videos": videos,
        },
    )

    posts = asyncio.run(YouTubeAdapter().fetch_posts(TOKEN, since=datetime(2026, 1, 1, tzinfo=UTC)))

    assert [p["id"] for p in posts] == ["v1", "v2"]


def test_fetch_posts_skips_private_and_malformed_items(monkeypatch):
    items = [
        _playlist_item("private", published=None),
        {"contentDetails": {}},
        "not-a-dict",
        _playlist_item("ok"),
    ]
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": items}),
            "videos": _json(
                {
                    "items": [
                        {
                            "id": "private",
                            "snippet": {"publishedAt": "2026-01-01T00:00:00Z"},
                            "status": {"privacyStatus": "private", "uploadStatus": "processed"},
                        },
                        {
                            "id": "ok",
                            "snippet": {
                                "title": "Title ok",
                                "description": "desc",
                                "publishedAt": "2026-01-01T00:00:00Z",
                            },
                            "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                        },
                    ]
                }
            ),
        },
    )

    posts = asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))

    assert [p["id"] for p in posts] == ["ok"]


@pytest.mark.parametrize(
    "status",
    [
        {"privacyStatus": "private", "uploadStatus": "processed", "publishAt": "2099-01-01T00:00:00Z"},
        {"privacyStatus": "unlisted", "uploadStatus": "processed"},
        {"privacyStatus": "public", "uploadStatus": "uploaded"},
        {"privacyStatus": "public", "uploadStatus": "processed", "publishAt": "2099-01-01T00:00:00Z"},
        {},
    ],
)
def test_fetch_posts_excludes_private_unlisted_scheduled_and_unknown_states(monkeypatch, status):
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("v1")]}),
            "videos": _json(
                {
                    "items": [
                        {
                            "id": "v1",
                            "snippet": {"publishedAt": "2026-01-01T00:00:00Z"},
                            "status": status,
                        }
                    ]
                }
            ),
        },
    )

    assert asyncio.run(YouTubeAdapter().fetch_posts(TOKEN)) == []


def test_fetch_posts_accepts_explicit_null_publish_at(monkeypatch):
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("v1")]}),
            "videos": _json(
                {
                    "items": [
                        {
                            "id": "v1",
                            "snippet": {"publishedAt": "2026-01-01T00:00:00Z"},
                            "status": {
                                "privacyStatus": "public",
                                "uploadStatus": "processed",
                                "publishAt": None,
                            },
                        }
                    ]
                }
            ),
        },
    )

    posts = asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))
    assert [post["id"] for post in posts] == ["v1"]


@pytest.mark.parametrize(
    "published_at",
    [None, "not-a-time", "2026-01-01T00:00:00", "2099-01-01T00:00:00Z"],
)
def test_fetch_posts_excludes_missing_invalid_and_future_publication_times(monkeypatch, published_at):
    snippet = {"title": "Title", "description": "desc"}
    if published_at is not None:
        snippet["publishedAt"] = published_at
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("v1")]}),
            "videos": _json(
                {
                    "items": [
                        {
                            "id": "v1",
                            "snippet": snippet,
                            "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                        }
                    ]
                }
            ),
        },
    )

    assert asyncio.run(YouTubeAdapter().fetch_posts(TOKEN)) == []


def test_fetch_posts_excludes_deleted_or_unavailable_video_missing_from_metadata(monkeypatch):
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("deleted")]}),
            "videos": _json({"items": []}),
        },
    )

    assert asyncio.run(YouTubeAdapter().fetch_posts(TOKEN)) == []


def test_fetch_posts_metadata_lookup_failure_fails_safely(monkeypatch):
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("v1")]}),
            "videos": _json({"error": {}}, status=503),
        },
    )

    with pytest.raises(AdapterError):
        asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))


def test_fetch_posts_malformed_video_metadata_fails_closed(monkeypatch):
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("v1")]}),
            "videos": _json({"items": "malformed"}),
        },
    )

    with pytest.raises(AdapterError):
        asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))


def test_targeted_publication_verification_batches_at_50_without_playlist_fetch(monkeypatch):
    calls = _mock_http(
        monkeypatch,
        {
            "videos": lambda request: httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": video_id,
                            "snippet": {"publishedAt": "2026-01-01T00:00:00Z"},
                            "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                        }
                        for video_id in request.url.params.get("id", "").split(",")
                    ]
                },
            )
        },
    )
    ids = [f"video-{index}" for index in range(51)]

    results = asyncio.run(YouTubeAdapter().verify_publication(TOKEN, ids))

    video_calls = _calls_to(calls, "videos")
    assert [len(call.url.params["id"].split(",")) for call in video_calls] == [50, 1]
    assert all(call.url.params["part"] == "snippet,status" for call in video_calls)
    assert len(results) == 51
    assert all(result.eligible for result in results.values())
    assert not _calls_to(calls, "playlistItems")


@pytest.mark.parametrize(
    ("status", "published_at", "expected_reason"),
    [
        ("malformed", "2026-01-01T00:00:00Z", "unknown_state"),
        ({"privacyStatus": "public", "uploadStatus": "processed", "publishAt": {}}, "2026-01-01T00:00:00Z", "unknown_schedule_state"),
        ({"privacyStatus": "public", "uploadStatus": "processed", "publishAt": None}, "bad-time", "invalid_publication_timestamp"),
    ],
)
def test_targeted_publication_verification_rejects_malformed_provider_state(
    monkeypatch, status, published_at, expected_reason
):
    _mock_http(
        monkeypatch,
        {
            "videos": _json(
                {
                    "items": [
                        {
                            "id": "video-1",
                            "snippet": {"publishedAt": published_at},
                            "status": status,
                        }
                    ]
                }
            )
        },
    )

    result = asyncio.run(YouTubeAdapter().verify_publication(TOKEN, ["video-1"]))

    assert result["video-1"].eligible is False
    assert result["video-1"].reason == expected_reason


def test_fetch_posts_stops_on_repeated_page_token(monkeypatch):
    body = {"items": [_playlist_item("v1")], "nextPageToken": "same"}
    calls = _mock_http(
        monkeypatch,
        {"channels": _json(CHANNEL), "playlistItems": _json(body)},
    )

    asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))

    assert len(_calls_to(calls, "playlistItems")) == 2


def test_fetch_posts_rejects_multiple_channels(monkeypatch):
    two = {"items": [CHANNEL["items"][0], CHANNEL["items"][0]]}
    _mock_http(monkeypatch, {"channels": _json(two)})

    with pytest.raises(AdapterError):
        asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))


def test_fetch_posts_rejects_malformed_response(monkeypatch):
    _mock_http(
        monkeypatch,
        {"channels": _json(CHANNEL), "playlistItems": _json({"items": "oops"})},
    )

    with pytest.raises(AdapterError):
        asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))


def test_http_401_maps_to_auth_error(monkeypatch):
    _mock_http(
        monkeypatch,
        {"channels": _json(_google_error(401, "authError"), status=401)},
    )

    with pytest.raises(AdapterAuthError):
        asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))


def test_insufficient_permissions_is_permission_error_not_auth(monkeypatch):
    _mock_http(
        monkeypatch,
        {"commentThreads": _json(_google_error(403, "insufficientPermissions"), status=403)},
    )

    with pytest.raises(AdapterPermissionError) as exc_info:
        asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1"))

    assert not isinstance(exc_info.value, AdapterAuthError)


def test_forbidden_without_reason_is_permission_error(monkeypatch):
    _mock_http(monkeypatch, {"commentThreads": _json({"error": {}}, status=403)})

    with pytest.raises(AdapterPermissionError):
        asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1"))


def test_forbidden_with_non_json_body_is_permission_error(monkeypatch):
    _mock_http(
        monkeypatch,
        {"commentThreads": lambda request: httpx.Response(403, content=b"<html>")},
    )

    with pytest.raises(AdapterPermissionError):
        asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1"))


def test_comments_disabled_returns_empty_list(monkeypatch):
    _mock_http(
        monkeypatch,
        {"commentThreads": _json(_google_error(403, "commentsDisabled"), status=403)},
    )

    assert asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1")) == []


def test_quota_exceeded_maps_to_rate_limit_error(monkeypatch):
    _mock_http(
        monkeypatch,
        {"commentThreads": _json(_google_error(403, "quotaExceeded"), status=403)},
    )

    with pytest.raises(AdapterRateLimitError) as exc_info:
        asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1"))

    assert not isinstance(exc_info.value, AdapterAuthError)


def test_http_429_maps_to_rate_limit_error(monkeypatch):
    _mock_http(monkeypatch, {"videos": _json({"error": {}}, status=429)})

    with pytest.raises(AdapterRateLimitError):
        asyncio.run(YouTubeAdapter().fetch_metrics(TOKEN, ["v1"]))


def test_network_error_is_controlled(monkeypatch):
    def boom(request):
        raise httpx.ConnectError("boom")

    _mock_http(monkeypatch, {"channels": boom})

    with pytest.raises(AdapterError):
        asyncio.run(YouTubeAdapter().fetch_posts(TOKEN))


def test_fetch_metrics_batches_and_handles_missing_data(monkeypatch):
    def videos(request):
        ids = request.url.params["id"].split(",")
        items = []
        for video_id in ids:
            if video_id == "id2":
                continue  # deleted or private: YouTube omits it
            stats = {"viewCount": "10", "likeCount": "2"}
            if video_id == "id1":
                del stats["likeCount"]  # hidden like count
            items.append({"id": video_id, "statistics": stats})
        return httpx.Response(200, json={"items": items})

    calls = _mock_http(monkeypatch, {"videos": videos})
    ids = [f"id{i}" for i in range(120)] + ["id0", ""]

    metrics = asyncio.run(YouTubeAdapter().fetch_metrics(TOKEN, ids))

    batches = [len(c.url.params["id"].split(",")) for c in _calls_to(calls, "videos")]
    assert batches == [50, 50, 20]
    assert metrics["id0"] == {"views": 10, "likes": 2, "comments": None}
    assert metrics["id1"]["likes"] is None
    assert "id2" not in metrics
    assert len(metrics) == 119


def test_fetch_metrics_with_no_ids_makes_no_requests(monkeypatch):
    calls = _mock_http(monkeypatch, {})

    assert asyncio.run(YouTubeAdapter().fetch_metrics(TOKEN, [])) == {}
    assert calls == []


def test_fetch_metrics_rejects_malformed_response(monkeypatch):
    _mock_http(monkeypatch, {"videos": _json({"items": {"not": "a list"}})})

    with pytest.raises(AdapterError):
        asyncio.run(YouTubeAdapter().fetch_metrics(TOKEN, ["v1"]))


def test_fetch_comments_paginates(monkeypatch):
    def threads(request):
        if request.url.params.get("pageToken") == "c2":
            return httpx.Response(200, json={"items": [_thread("c3")]})
        return httpx.Response(
            200,
            json={"items": [_thread("c1"), _thread("c2")], "nextPageToken": "c2"},
        )

    calls = _mock_http(monkeypatch, {"commentThreads": threads})

    comments = asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1"))

    assert [c["id"] for c in comments] == ["c1", "c2", "c3"]
    assert comments[0] == {
        "id": "c1",
        "post_id": "vid1",
        "author_name": "Alice",
        "author_id": "UCalice",
        "text": "hello",
        "likes": 3,
        "reply_count": 2,
        "published_at": "2026-01-01T00:00:00Z",
    }
    assert _calls_to(calls, "commentThreads")[0].url.params["videoId"] == "vid1"


def test_fetch_comments_respects_limit(monkeypatch):
    items = [_thread("c1"), _thread("c2"), _thread("c3")]
    calls = _mock_http(monkeypatch, {"commentThreads": _json({"items": items})})

    comments = asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1", limit=2))

    assert [c["id"] for c in comments] == ["c1", "c2"]
    assert _calls_to(calls, "commentThreads")[0].url.params["maxResults"] == "2"


def test_fetch_comments_skips_malformed_threads(monkeypatch):
    items = [{"id": "bad", "snippet": {}}, "junk", _thread("ok")]
    _mock_http(monkeypatch, {"commentThreads": _json({"items": items})})

    comments = asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "vid1"))

    assert [c["id"] for c in comments] == ["ok"]


def test_fetch_comments_rejects_blank_post_id():
    with pytest.raises(ValueError):
        asyncio.run(YouTubeAdapter().fetch_comments(TOKEN, "  "))


def test_normalized_youtube_posts_use_shared_content_field(monkeypatch):
    _mock_http(
        monkeypatch,
        {
            "channels": _json(CHANNEL),
            "playlistItems": _json({"items": [_playlist_item("v1")]}),
        },
    )

    adapter = NormalizedPlatformAdapter(YouTubeAdapter())
    posts = asyncio.run(adapter.fetch_posts(TOKEN))

    assert len(posts) == 1
    assert posts[0]["platform"] == "youtube"
    assert posts[0]["content"] == "Title v1"
    assert posts[0]["title"] == "Title v1"
    assert posts[0]["published_at"] == "2026-01-01T00:00:00Z"
    assert posts[0]["url"] == "https://www.youtube.com/watch?v=v1"
    assert posts[0]["publication_verified"] is True
    assert posts[0]["publication_status"] == "published"
    assert posts[0]["visibility"] == "public"


def test_normalized_youtube_metrics_include_missing_video_and_fields(monkeypatch):
    def videos(request):
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "v1",
                        "statistics": {"viewCount": "10", "likeCount": "2"},
                    }
                ]
            },
        )

    _mock_http(monkeypatch, {"videos": videos})

    adapter = NormalizedPlatformAdapter(YouTubeAdapter())
    metrics = asyncio.run(adapter.fetch_metrics(TOKEN, ["v1", "missing"]))

    assert metrics["v1"] == {
        "post_id": "v1",
        "views": 10,
        "likes": 2,
        "comments": None,
        "shares": None,
        "reach": None,
        "impressions": None,
    }
    assert metrics["missing"] == {
        "post_id": "missing",
        "views": None,
        "likes": None,
        "comments": None,
        "shares": None,
        "reach": None,
        "impressions": None,
    }


def test_normalized_youtube_comments_keep_shared_fields(monkeypatch):
    _mock_http(
        monkeypatch,
        {"commentThreads": _json({"items": [_thread("c1", "Hello from YouTube")]})},
    )

    adapter = NormalizedPlatformAdapter(YouTubeAdapter())
    comments = asyncio.run(adapter.fetch_comments(TOKEN, "vid1"))

    assert len(comments) == 1
    assert comments[0]["id"] == "c1"
    assert comments[0]["post_id"] == "vid1"
    assert comments[0]["text"] == "Hello from YouTube"
    assert comments[0]["content"] == "Hello from YouTube"
    assert comments[0]["author_name"] == "Alice"
    assert comments[0]["published_at"] == "2026-01-01T00:00:00Z"
    assert comments[0]["sentiment"] is None


def test_normalized_youtube_publish_remains_unsupported():
    adapter = NormalizedPlatformAdapter(YouTubeAdapter())

    with pytest.raises(UnsupportedOperationError):
        asyncio.run(adapter.publish(TOKEN, {"title": "Not allowed"}))
