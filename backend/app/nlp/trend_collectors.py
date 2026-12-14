"""Google Trends and YouTube keyword trend collectors."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

YOUTUBE_API_URL = "https://www.googleapis.com/youtube/v3/search"
REQUEST_TIMEOUT = 10


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _google_trends_provider(
    keyword: str,
    geo: str,
    timeframe: str,
) -> list[dict[str, Any]]:
    """Fetch interest-over-time data from Google Trends."""
    from pytrends.request import TrendReq

    trends = TrendReq(
        hl="en-IN",
        tz=330,
        timeout=(10, 25),
        retries=1,
        backoff_factor=0.2,
    )
    trends.build_payload([keyword], timeframe=timeframe, geo=geo)
    frame = trends.interest_over_time()

    if frame.empty or keyword not in frame.columns:
        return []

    return [
        {
            "timestamp": index.isoformat(),
            "interest": int(row[keyword]),
        }
        for index, row in frame.iterrows()
        if not row.get("isPartial", False)
    ]


def _youtube_search_provider(
    query: str,
    api_key: str,
    region: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Search public YouTube videos ordered by view count."""
    with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
        response = client.get(
            YOUTUBE_API_URL,
            params={
                "part": "snippet",
                "q": query,
                "type": "video",
                "order": "viewCount",
                "regionCode": region,
                "maxResults": limit,
                "key": api_key,
            },
        )
        response.raise_for_status()
        body = response.json()

    items = body.get("items", [])
    if not isinstance(items, list):
        raise TypeError("Unexpected YouTube response")

    results = []
    for item in items:
        if not isinstance(item, dict):
            continue

        identifier = item.get("id")
        snippet = item.get("snippet")
        if not isinstance(identifier, dict) or not isinstance(snippet, dict):
            continue

        video_id = identifier.get("videoId")
        if not isinstance(video_id, str) or not video_id:
            continue

        results.append(
            {
                "video_id": video_id,
                "title": snippet.get("title", ""),
                "channel": snippet.get("channelTitle", ""),
                "published_at": snippet.get("publishedAt"),
                "url": f"https://www.youtube.com/watch?v={video_id}",
            }
        )

    return results


class TrendCollector:
    """Collect trends with TTL caching and explicit fallback status."""

    def __init__(
        self,
        *,
        cache_ttl: int = 900,
        google_provider: Callable | None = None,
        youtube_provider: Callable | None = None,
        youtube_api_key: str | None = None,
    ) -> None:
        if cache_ttl < 0:
            raise ValueError("cache_ttl cannot be negative")

        self.cache_ttl = cache_ttl
        self.google_provider = google_provider or _google_trends_provider
        self.youtube_provider = youtube_provider or _youtube_search_provider
        self.youtube_api_key = (
            settings.youtube_api_key if youtube_api_key is None else youtube_api_key
        )
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def clear_cache(self) -> None:
        """Clear cached collection results."""
        self._cache.clear()

    def _cached(self, key: str) -> dict[str, Any] | None:
        entry = self._cache.get(key)
        if entry is None:
            return None

        expires_at, result = entry
        if time.monotonic() >= expires_at:
            self._cache.pop(key, None)
            return None

        cached = deepcopy(result)
        cached["cache_hit"] = True
        return cached

    def _save_cache(self, key: str, result: dict[str, Any]) -> None:
        if self.cache_ttl > 0:
            self._cache[key] = (
                time.monotonic() + self.cache_ttl,
                deepcopy(result),
            )

    def _collect(
        self,
        *,
        source: str,
        query: str,
        cache_key: str,
        provider: Callable[[], list[dict[str, Any]]],
        seeded_data: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        cached = self._cached(cache_key)
        if cached is not None:
            return cached

        checked_at = _timestamp()

        try:
            data = provider()
            if not isinstance(data, list):
                raise TypeError("Provider returned invalid data")

            result = {
                "source": source,
                "query": query,
                "checked_at": checked_at,
                "status": "checked",
                "fallback_used": False,
                "cache_hit": False,
                "data": data,
            }
            self._save_cache(cache_key, result)
            return result

        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s trend collection failed: %s",
                source,
                type(exc).__name__,
            )

            return {
                "source": source,
                "query": query,
                "checked_at": checked_at,
                "status": "failed",
                "fallback_used": bool(seeded_data),
                "cache_hit": False,
                "data": deepcopy(seeded_data or []),
            }

    def collect_google_trends(
        self,
        keyword: str,
        *,
        geo: str = "IN",
        timeframe: str = "now 7-d",
        seeded_data: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Collect Google search interest for one keyword."""
        if not isinstance(keyword, str) or not keyword.strip():
            raise ValueError("keyword must be a non-empty string")

        normalized = keyword.strip()
        key = f"google:{geo}:{timeframe}:{normalized.lower()}"

        return self._collect(
            source="google_trends",
            query=normalized,
            cache_key=key,
            provider=lambda: self.google_provider(normalized, geo, timeframe),
            seeded_data=seeded_data,
        )

    def collect_youtube_search(
        self,
        query: str,
        *,
        region: str = "IN",
        limit: int = 10,
        seeded_data: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Collect public YouTube search results ordered by view count."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")

        normalized = query.strip()
        key = f"youtube:{region}:{limit}:{normalized.lower()}"

        def provider() -> list[dict[str, Any]]:
            if not self.youtube_api_key:
                raise RuntimeError("YouTube API key is not configured")

            return self.youtube_provider(
                normalized,
                self.youtube_api_key,
                region,
                limit,
            )

        return self._collect(
            source="youtube_search",
            query=normalized,
            cache_key=key,
            provider=provider,
            seeded_data=seeded_data,
        )
