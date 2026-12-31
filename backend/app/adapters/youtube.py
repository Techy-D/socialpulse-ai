"""Read-only YouTube Data API adapter."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import httpx

from app.adapters.base import JsonDict, PlatformAdapter
from app.adapters.errors import (
    AdapterAuthError,
    AdapterError,
    AdapterPermissionError,
    AdapterRateLimitError,
    UnsupportedOperationError,
)
from app.adapters.publication import PublicationVerification

logger = logging.getLogger(__name__)

_API_BASE = "https://www.googleapis.com/youtube/v3"
_TIMEOUT = 10
_MAX_PAGES = 20
_PLAYLIST_PAGE_SIZE = 50
_VIDEOS_BATCH_SIZE = 50
_COMMENTS_PAGE_SIZE = 100
_RATE_LIMIT_REASONS = frozenset(
    {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}
)


class _CommentsDisabledError(AdapterError):
    """The video has comments turned off."""


def _error_reason(response: httpx.Response) -> str | None:
    """Return Google's error reason (e.g. quotaExceeded), without logging it."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if not isinstance(error, dict):
        return None
    errors = error.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = errors[0].get("reason")
        if isinstance(reason, str):
            return reason
    return None


async def _get(
    client: httpx.AsyncClient,
    path: str,
    access_token: str,
    params: dict[str, str | int],
) -> dict:
    try:
        r = await client.get(
            f"{_API_BASE}/{path}",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    except httpx.RequestError as exc:
        # Exception type only: messages can include request details.
        logger.error("YouTube API request failed: %s", type(exc).__name__)
        raise AdapterError("YouTube API request failed") from None

    if r.status_code != 200:
        # Status only: response bodies are never logged.
        logger.error("YouTube API call failed: HTTP %s", r.status_code)
        if r.status_code == 401:
            # The only case where refreshing the access token can help.
            raise AdapterAuthError("YouTube rejected the access token")
        if r.status_code == 403:
            reason = _error_reason(r)
            if reason == "commentsDisabled":
                raise _CommentsDisabledError("comments are disabled for this video")
            if reason in _RATE_LIMIT_REASONS:
                raise AdapterRateLimitError("YouTube quota or rate limit exceeded")
            # Valid token, forbidden request: refreshing the token would not help.
            raise AdapterPermissionError("YouTube forbids this request")
        if r.status_code == 429:
            raise AdapterRateLimitError("YouTube quota or rate limit exceeded")
        raise AdapterError("YouTube API returned an error")

    try:
        body = r.json()
    except ValueError:
        raise AdapterError("unreadable YouTube API response") from None
    if not isinstance(body, dict):
        raise AdapterError("unexpected YouTube API response shape")
    return body


def _items(body: dict) -> list[dict]:
    items = body.get("items")
    if items is None:
        return []
    if not isinstance(items, list):
        raise AdapterError("unexpected YouTube API response shape")
    return [item for item in items if isinstance(item, dict)]


def _next_token(body: dict) -> str | None:
    token = body.get("nextPageToken")
    return token if isinstance(token, str) and token else None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _count(value: object) -> int | None:
    """YouTube returns counts as numeric strings; hidden counts are absent."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _normalize_post(item: dict) -> dict | None:
    snippet = item.get("snippet")
    snippet = snippet if isinstance(snippet, dict) else {}
    status = item.get("status")
    status = status if isinstance(status, dict) else {}

    video_id = item.get("id")
    if not isinstance(video_id, str) or not video_id:
        return None

    # A playlist item's videoPublishedAt can be the creation time for
    # unpublished private/unlisted videos, so verify the Video resource state.
    if status.get("privacyStatus") != "public":
        return None
    if status.get("uploadStatus") != "processed":
        return None
    if "publishAt" in status and status["publishAt"] is not None:
        return None

    published_value = snippet.get("publishedAt")
    if not isinstance(published_value, str):
        return None
    try:
        published = datetime.fromisoformat(published_value)
    except ValueError:
        return None
    if published.tzinfo is None or published > datetime.now(UTC):
        return None

    return {
        "id": video_id,
        "platform": "youtube",
        "title": _text(snippet.get("title")),
        "description": _text(snippet.get("description")),
        "published_at": published_value,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "publication_status": "published",
        "visibility": "public",
        "publication_verified": True,
    }


def _publication_verification(item: dict | None) -> PublicationVerification:
    """Classify current videos.list metadata without using stored post status."""
    if item is None:
        return PublicationVerification(False, "unavailable")
    status = item.get("status")
    if not isinstance(status, dict):
        return PublicationVerification(False, "unknown_state")
    if "publishAt" in status and status["publishAt"] is not None:
        reason = "scheduled" if isinstance(status["publishAt"], str) and status["publishAt"] else "unknown_schedule_state"
        return PublicationVerification(False, reason)
    privacy = status.get("privacyStatus")
    if privacy == "private":
        return PublicationVerification(False, "private")
    if privacy == "unlisted":
        return PublicationVerification(False, "unlisted")
    if privacy != "public":
        return PublicationVerification(False, "unknown_visibility")
    upload_status = status.get("uploadStatus")
    if upload_status == "deleted":
        return PublicationVerification(False, "unavailable")
    if upload_status != "processed":
        return PublicationVerification(False, "unprocessed_or_unknown")
    post = _normalize_post(item)
    if post is None:
        return PublicationVerification(False, "invalid_publication_timestamp")
    return PublicationVerification(True, "verified_public", post["published_at"])


def _normalize_comment(item: dict, post_id: str) -> dict | None:
    comment_id = item.get("id")
    if not isinstance(comment_id, str) or not comment_id:
        return None

    thread = item.get("snippet")
    thread = thread if isinstance(thread, dict) else {}
    top = thread.get("topLevelComment")
    top = top if isinstance(top, dict) else {}
    snippet = top.get("snippet")
    if not isinstance(snippet, dict):
        return None

    text = snippet.get("textDisplay")
    if not isinstance(text, str):
        text = snippet.get("textOriginal")
    if not isinstance(text, str):
        return None

    author_channel = snippet.get("authorChannelId")
    author_id = author_channel.get("value") if isinstance(author_channel, dict) else None

    return {
        "id": comment_id,
        "post_id": post_id,
        "author_name": _text(snippet.get("authorDisplayName")),
        "author_id": author_id if isinstance(author_id, str) else None,
        "text": text,
        "likes": _count(snippet.get("likeCount")),
        "reply_count": _count(thread.get("totalReplyCount")),
        "published_at": snippet.get("publishedAt")
        if _parse_time(snippet.get("publishedAt"))
        else None,
    }


async def _uploads_playlist_id(client: httpx.AsyncClient, access_token: str) -> str:
    body = await _get(
        client,
        "channels",
        access_token,
        {"part": "contentDetails", "mine": "true"},
    )
    items = _items(body)
    if not items:
        raise AdapterError("no YouTube channel on this account")
    if len(items) > 1:
        raise AdapterError("multiple YouTube channels are not supported")

    details = items[0].get("contentDetails")
    related = details.get("relatedPlaylists") if isinstance(details, dict) else None
    uploads = related.get("uploads") if isinstance(related, dict) else None
    if not isinstance(uploads, str) or not uploads:
        raise AdapterError("channel response had no uploads playlist")
    return uploads


class YouTubeAdapter(PlatformAdapter):
    """Read-only YouTube adapter. Credentials are passed per call; nothing is stored."""

    platform = "youtube"

    async def fetch_posts(
        self,
        access_token: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
        since: datetime | None = None,
    ) -> Sequence[JsonDict]:
        """Return recent uploads, newest first.

        Pages internally until ``limit`` posts are collected (at most 20 pages).
        ``cursor`` sets the starting page token.
        """
        if limit <= 0:
            return []
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)

        posts: list[dict] = []
        token = cursor
        seen: set[str] = {cursor} if cursor else set()

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            playlist_id = await _uploads_playlist_id(client, access_token)

            for _ in range(_MAX_PAGES):
                params: dict[str, str | int] = {
                    "part": "snippet,contentDetails",
                    "playlistId": playlist_id,
                    "maxResults": min(_PLAYLIST_PAGE_SIZE, limit - len(posts)),
                }
                if token:
                    params["pageToken"] = token
                body = await _get(client, "playlistItems", access_token, params)

                playlist_items = _items(body)
                video_ids = []
                for item in playlist_items:
                    details = item.get("contentDetails")
                    video_id = details.get("videoId") if isinstance(details, dict) else None
                    if isinstance(video_id, str) and video_id:
                        video_ids.append(video_id)

                videos: dict[str, dict] = {}
                if video_ids:
                    video_body = await _get(
                        client,
                        "videos",
                        access_token,
                        {"part": "snippet,status", "id": ",".join(video_ids)},
                    )
                    videos = {
                        video["id"]: video
                        for video in _items(video_body)
                        if isinstance(video.get("id"), str)
                    }

                for item in playlist_items:
                    details = item.get("contentDetails")
                    video_id = details.get("videoId") if isinstance(details, dict) else None
                    provider_video = videos.get(video_id) if isinstance(video_id, str) else None
                    post = _normalize_post(provider_video) if provider_video is not None else None
                    if post is None:
                        continue
                    published = _parse_time(post["published_at"])
                    if since is not None and published is not None and published < since:
                        # Uploads are newest first: everything after this is older.
                        return posts
                    posts.append(post)
                    if len(posts) >= limit:
                        return posts

                token = _next_token(body)
                if token is None or token in seen:
                    break
                seen.add(token)

        return posts

    async def verify_publication(
        self,
        access_token: str,
        post_ids: Sequence[str],
    ) -> Mapping[str, PublicationVerification]:
        """Verify only supplied IDs using videos.list batches of at most 50."""
        ids = list(dict.fromkeys(value for value in post_ids if isinstance(value, str) and value))
        if not ids:
            return {}

        results: dict[str, PublicationVerification] = {}
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            for start in range(0, len(ids), _VIDEOS_BATCH_SIZE):
                batch = ids[start : start + _VIDEOS_BATCH_SIZE]
                body = await _get(
                    client,
                    "videos",
                    access_token,
                    {"part": "snippet,status", "id": ",".join(batch)},
                )
                videos = {
                    video["id"]: video
                    for video in _items(body)
                    if isinstance(video.get("id"), str)
                }
                for video_id in batch:
                    results[video_id] = _publication_verification(videos.get(video_id))
        return results

    async def fetch_metrics(
        self,
        access_token: str,
        post_ids: Sequence[str],
    ) -> Mapping[str, JsonDict]:
        """Return views, likes and comments per video; hidden counts are None.

        Videos YouTube does not return (deleted or private) are omitted.
        """
        ids = list(dict.fromkeys(i for i in post_ids if isinstance(i, str) and i))
        metrics: dict[str, JsonDict] = {}
        if not ids:
            return metrics

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            for start in range(0, len(ids), _VIDEOS_BATCH_SIZE):
                batch = ids[start : start + _VIDEOS_BATCH_SIZE]
                body = await _get(
                    client,
                    "videos",
                    access_token,
                    {"part": "statistics", "id": ",".join(batch)},
                )
                requested = set(batch)
                for item in _items(body):
                    video_id = item.get("id")
                    if not isinstance(video_id, str) or video_id not in requested:
                        continue
                    stats = item.get("statistics")
                    stats = stats if isinstance(stats, dict) else {}
                    metrics[video_id] = {
                        "views": _count(stats.get("viewCount")),
                        "likes": _count(stats.get("likeCount")),
                        "comments": _count(stats.get("commentCount")),
                    }

        return metrics

    async def fetch_comments(
        self,
        access_token: str,
        post_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Sequence[JsonDict]:
        """Return top-level comments, newest first. Disabled comments give an empty list."""
        if not isinstance(post_id, str) or not post_id.strip():
            raise ValueError("post_id must be a non-empty string")
        if limit <= 0:
            return []

        comments: list[dict] = []
        token = cursor
        seen: set[str] = {cursor} if cursor else set()

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                for _ in range(_MAX_PAGES):
                    params: dict[str, str | int] = {
                        "part": "snippet",
                        "videoId": post_id,
                        "maxResults": min(_COMMENTS_PAGE_SIZE, limit - len(comments)),
                        "order": "time",
                        "textFormat": "plainText",
                    }
                    if token:
                        params["pageToken"] = token
                    body = await _get(client, "commentThreads", access_token, params)

                    for item in _items(body):
                        comment = _normalize_comment(item, post_id)
                        if comment is None:
                            continue
                        comments.append(comment)
                        if len(comments) >= limit:
                            return comments

                    token = _next_token(body)
                    if token is None or token in seen:
                        break
                    seen.add(token)
        except _CommentsDisabledError:
            return []

        return comments

    async def publish(
        self,
        access_token: str,
        content: JsonDict,
    ) -> JsonDict:
        """Not supported: the connected account only has read-only access."""
        raise UnsupportedOperationError(
            "YouTube publishing is not supported: the connection is read-only "
            "(youtube.readonly) and no upload authorization has been granted"
        )
