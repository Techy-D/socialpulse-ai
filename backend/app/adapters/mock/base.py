"""Shared mock adapter backed by generated SocialPulse demo data."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from app.adapters.base import PlatformAdapter


class MockPlatformAdapter(PlatformAdapter):
    """Reusable mock implementation for social platform adapters."""

    def __init__(self, tables: Mapping[str, Sequence[Mapping[str, Any]]]):
        self._accounts = {
            row["id"]: row
            for row in tables.get("social_accounts", [])
        }
        self._posts = list(tables.get("posts", []))
        self._metrics = list(tables.get("post_metrics", []))
        self._feedback = list(tables.get("feedback", []))
        self._sentiments = {
            row["feedback_id"]: row
            for row in tables.get("sentiment_results", [])
        }

    def _platform_posts(self) -> list[dict[str, Any]]:
        """Return posts belonging to this adapter's platform."""
        return [
            {
                **post,
                "platform": self._accounts[post["social_account_id"]]["platform"],
                "account_name": self._accounts[post["social_account_id"]]["account_name"],
            }
            for post in self._posts
            if post["social_account_id"] in self._accounts
            and self._accounts[post["social_account_id"]]["platform"] == self.platform
        ]

    async def fetch_posts(
        self,
        access_token: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
        since: datetime | None = None,
    ) -> Sequence[dict[str, Any]]:
        posts = sorted(
            self._platform_posts(),
            key=lambda post: post["published_at"],
            reverse=True,
        )

        if since is not None:
            posts = [
                post for post in posts
                if datetime.fromisoformat(post["published_at"]) >= since
            ]

        if cursor is not None:
            positions = [
                index for index, post in enumerate(posts)
                if post["id"] == cursor
            ]
            if positions:
                posts = posts[positions[0] + 1:]

        return posts[:max(0, limit)]

    async def fetch_metrics(
        self,
        access_token: str,
        post_ids: Sequence[str],
    ) -> Mapping[str, dict[str, Any]]:
        requested = set(post_ids)
        platform_post_ids = {
            post["id"] for post in self._platform_posts()
        }

        return {
            row["post_id"]: {
                key: value
                for key, value in row.items()
                if key != "post_id"
            }
            for row in self._metrics
            if row["post_id"] in requested
            and row["post_id"] in platform_post_ids
        }

    async def fetch_comments(
        self,
        access_token: str,
        post_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Sequence[dict[str, Any]]:
        platform_post_ids = {
            post["id"] for post in self._platform_posts()
        }

        if post_id not in platform_post_ids:
            return []

        comments = [
            {
                **feedback,
                "sentiment": self._sentiments.get(feedback["id"]),
            }
            for feedback in self._feedback
            if feedback["post_id"] == post_id
        ]

        if cursor is not None:
            positions = [
                index for index, comment in enumerate(comments)
                if comment["id"] == cursor
            ]
            if positions:
                comments = comments[positions[0] + 1:]

        return comments[:max(0, limit)]

    async def publish(
        self,
        access_token: str,
        content: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Simulate publishing without calling a real platform API."""
        return {
            "id": f"mock-{self.platform}-published",
            "platform": self.platform,
            "content": dict(content),
            "status": "simulated",
            "is_mock": True,
        }
