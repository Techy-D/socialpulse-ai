"""Normalize platform adapter responses into a shared SocialPulse format."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def normalize_post(post: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a platform post while preserving platform-specific fields."""
    result = dict(post)
    result["platform"] = str(result.get("platform", "")).lower()

    # YouTube's title is its primary display content.
    if "content" not in result or result["content"] is None:
        result["content"] = result.get("title")

    result.setdefault("published_at", None)
    return result


def normalize_metrics(
    post_id: str,
    metrics: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return a consistent metrics object with unavailable values as None."""
    source = dict(metrics or {})
    result = {
        "post_id": post_id,
        "views": source.get("views"),
        "likes": source.get("likes"),
        "comments": source.get("comments"),
        "shares": source.get("shares"),
        "reach": source.get("reach"),
        "impressions": source.get("impressions"),
    }

    for key in ("id", "recorded_at"):
        if key in source:
            result[key] = source[key]

    return result


def normalize_comment(comment: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize comment text and sentiment while preserving extra fields."""
    result = dict(comment)

    if "text" not in result or result["text"] is None:
        result["text"] = result.get("content")

    if "content" not in result or result["content"] is None:
        result["content"] = result.get("text")

    result.setdefault("author_name", None)
    result.setdefault("published_at", result.get("feedback_created_at"))
    result.setdefault("sentiment", None)

    return result
