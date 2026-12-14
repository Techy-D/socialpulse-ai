"""Read-only Instagram Graph API adapter using Meta Unified Login."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from app.adapters.base import JsonDict, PlatformAdapter
from app.adapters.errors import (
    AdapterAuthError,
    AdapterError,
    AdapterPermissionError,
    AdapterRateLimitError,
    UnsupportedOperationError,
)

logger = logging.getLogger(__name__)

_API_BASE = "https://graph.facebook.com/v27.0"
_TIMEOUT = 15
_MAX_PAGES = 20


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    return result if result.tzinfo else result.replace(tzinfo=UTC)


class InstagramAdapter(PlatformAdapter):
    """Read-only Instagram adapter using a Unified Login access token."""

    platform = "instagram"

    def __init__(
        self,
        instagram_user_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        api_base: str = _API_BASE,
    ) -> None:
        if not isinstance(instagram_user_id, str) or not instagram_user_id.strip():
            raise ValueError("instagram_user_id must be a non-empty string")

        self.instagram_user_id = instagram_user_id.strip()
        self._transport = transport
        self._api_base = api_base.rstrip("/")

    async def _get(
        self,
        path: str,
        access_token: str,
        params: dict[str, str | int],
    ) -> dict[str, Any]:
        if not isinstance(access_token, str) or not access_token.strip():
            raise AdapterAuthError("Instagram access token is missing")

        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=_TIMEOUT,
            ) as client:
                response = await client.get(
                    f"{self._api_base}/{path.lstrip('/')}",
                    params=params,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            logger.error("Instagram request failed: %s", type(exc).__name__)
            raise AdapterError("Instagram API request failed") from None

        if response.status_code != 200:
            logger.error("Instagram API returned HTTP %s", response.status_code)

            if response.status_code == 401:
                raise AdapterAuthError("Instagram rejected the access token")
            if response.status_code == 403:
                raise AdapterPermissionError(
                    "Instagram denied this operation; check granted permissions"
                )
            if response.status_code == 429:
                raise AdapterRateLimitError("Instagram rate limit exceeded")

            try:
                body = response.json()
            except ValueError:
                body = {}

            error = body.get("error", {}) if isinstance(body, dict) else {}
            if isinstance(error, dict) and error.get("code") == 190:
                raise AdapterAuthError("Instagram rejected the access token")

            raise AdapterError("Instagram API returned an error")

        try:
            body = response.json()
        except ValueError:
            raise AdapterError("Instagram returned unreadable JSON") from None

        if not isinstance(body, dict):
            raise AdapterError("Unexpected Instagram response shape")

        return body

    @staticmethod
    def _items(body: dict[str, Any]) -> list[dict[str, Any]]:
        items = body.get("data", [])
        if not isinstance(items, list):
            raise AdapterError("Unexpected Instagram data response")
        return [item for item in items if isinstance(item, dict)]

    @staticmethod
    def _normalize_post(item: dict[str, Any]) -> dict[str, Any] | None:
        post_id = item.get("id")
        if not isinstance(post_id, str) or not post_id:
            return None

        timestamp = item.get("timestamp")
        return {
            "id": post_id,
            "platform": "instagram",
            "content": item.get("caption") or "",
            "caption": item.get("caption") or "",
            "media_type": item.get("media_type"),
            "media_url": item.get("media_url"),
            "url": item.get("permalink"),
            "permalink": item.get("permalink"),
            "published_at": timestamp if _parse_time(timestamp) else None,
            "username": item.get("username"),
        }

    async def fetch_posts(
        self,
        access_token: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
        since: datetime | None = None,
    ) -> Sequence[JsonDict]:
        if limit <= 0:
            return []

        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)

        posts: list[dict[str, Any]] = []
        after = cursor
        seen: set[str] = {cursor} if cursor else set()

        for _ in range(_MAX_PAGES):
            params: dict[str, str | int] = {
                "fields": ("id,caption,media_type,media_url,permalink,timestamp,username"),
                "limit": min(100, limit - len(posts)),
            }
            if after:
                params["after"] = after

            body = await self._get(
                f"{self.instagram_user_id}/media",
                access_token,
                params,
            )

            for item in self._items(body):
                post = self._normalize_post(item)
                if post is None:
                    continue

                published = _parse_time(post["published_at"])
                if since is not None and published is not None and published < since:
                    return posts

                posts.append(post)
                if len(posts) >= limit:
                    return posts

            paging = body.get("paging")
            paging = paging if isinstance(paging, dict) else {}
            cursors = paging.get("cursors")
            cursors = cursors if isinstance(cursors, dict) else {}
            next_cursor = cursors.get("after")

            if not isinstance(next_cursor, str) or not next_cursor:
                break
            if next_cursor in seen:
                break

            seen.add(next_cursor)
            after = next_cursor

        return posts

    async def fetch_metrics(
        self,
        access_token: str,
        post_ids: Sequence[str],
    ) -> Mapping[str, JsonDict]:
        raise UnsupportedOperationError(
            "Instagram insights require additional permission and metric "
            "availability checks; metrics are not enabled in this adapter yet"
        )

    async def fetch_comments(
        self,
        access_token: str,
        post_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Sequence[JsonDict]:
        if not isinstance(post_id, str) or not post_id.strip():
            raise ValueError("post_id must be a non-empty string")
        if limit <= 0:
            return []

        comments: list[dict[str, Any]] = []
        after = cursor
        seen: set[str] = {cursor} if cursor else set()

        for _ in range(_MAX_PAGES):
            params: dict[str, str | int] = {
                "fields": "id,text,timestamp,username,like_count",
                "limit": min(100, limit - len(comments)),
            }
            if after:
                params["after"] = after

            body = await self._get(
                f"{post_id}/comments",
                access_token,
                params,
            )

            for item in self._items(body):
                comment_id = item.get("id")
                text = item.get("text")
                if not isinstance(comment_id, str) or not isinstance(text, str):
                    continue

                comments.append(
                    {
                        "id": comment_id,
                        "post_id": post_id,
                        "text": text,
                        "content": text,
                        "author_name": item.get("username"),
                        "published_at": item.get("timestamp"),
                        "likes": item.get("like_count"),
                    }
                )

                if len(comments) >= limit:
                    return comments

            paging = body.get("paging")
            paging = paging if isinstance(paging, dict) else {}
            cursors = paging.get("cursors")
            cursors = cursors if isinstance(cursors, dict) else {}
            next_cursor = cursors.get("after")

            if not isinstance(next_cursor, str) or not next_cursor:
                break
            if next_cursor in seen:
                break

            seen.add(next_cursor)
            after = next_cursor

        return comments

    async def publish(
        self,
        access_token: str,
        content: JsonDict,
    ) -> JsonDict:
        raise UnsupportedOperationError(
            "Instagram publishing is not enabled in this read-only adapter"
        )
