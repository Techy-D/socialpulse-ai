"""Adapter wrapper that provides a consistent SocialPulse response format."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from app.adapters.base import PlatformAdapter
from app.adapters.normalization import (
    normalize_comment,
    normalize_metrics,
    normalize_post,
)


class NormalizedPlatformAdapter(PlatformAdapter):
    """Normalize read responses without changing the underlying adapter."""

    def __init__(self, adapter: PlatformAdapter) -> None:
        self.adapter = adapter
        self.platform = adapter.platform.lower()

    async def fetch_posts(
        self,
        access_token: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
        since: datetime | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        posts = await self.adapter.fetch_posts(
            access_token,
            limit=limit,
            cursor=cursor,
            since=since,
        )
        return [normalize_post(post) for post in posts]

    async def fetch_metrics(
        self,
        access_token: str,
        post_ids: Sequence[str],
    ) -> Mapping[str, Mapping[str, Any]]:
        metrics_by_post = await self.adapter.fetch_metrics(access_token, post_ids)
        return {
            post_id: normalize_metrics(post_id, metrics_by_post.get(post_id))
            for post_id in post_ids
        }

    async def fetch_comments(
        self,
        access_token: str,
        post_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        comments = await self.adapter.fetch_comments(
            access_token,
            post_id,
            limit=limit,
            cursor=cursor,
        )
        return [normalize_comment(comment) for comment in comments]

    async def publish(
        self,
        access_token: str,
        content: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Delegate publishing unchanged to preserve platform-specific behavior."""
        return await self.adapter.publish(access_token, content)
