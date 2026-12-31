"""Shared checks for provider-verified publication state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class PublicationVerification:
    """Current provider-state result, separate from stored lifecycle status."""

    eligible: bool
    reason: str
    published_at: str | None = None


def is_verified_youtube_publication(
    platform: str,
    post: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Return whether a YouTube adapter explicitly verified a public, past post."""
    if platform.lower() != "youtube":
        return False
    if (
        post.get("publication_verified") is not True
        or post.get("publication_status") != "published"
        or post.get("visibility") != "public"
    ):
        return False

    value = post.get("published_at")
    if not isinstance(value, str):
        return False
    try:
        published_at = datetime.fromisoformat(value)
    except ValueError:
        return False
    if published_at.tzinfo is None:
        return False

    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return published_at <= current_time
