"""One YouTube sync run: fetch posts and metrics, persist them idempotently.

The adapter and token services are async while the Supabase client is
synchronous, so the async work is one self-contained ``asyncio.run`` call and
all database access happens outside it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from postgrest.exceptions import APIError
from supabase import Client

from app.adapters.errors import (
    AdapterAuthError,
    AdapterError,
    AdapterPermissionError,
    AdapterRateLimitError,
)
from app.adapters.publication import is_verified_youtube_publication
from app.adapters.youtube import YouTubeAdapter
from app.analytics.ingestion import upsert_ingested_posts
from app.analytics.metric_snapshot import build_metric_snapshot, legacy_metric_columns
from app.analytics.normalizer import normalize_metrics
from app.core.config import settings
from app.core.crypto import TokenEncryptionConfigError
from app.services.sync_jobs import LeaseLostError
from app.services.token_store import (
    SocialAccountNotFoundError,
    TokensNotStoredError,
    get_tokens_for_adapter,
)
from app.services.youtube_oauth import (
    OAuthConfigError,
    YouTubeOAuthError,
    YouTubePermanentRefreshError,
    YouTubeReauthorizationRequiredError,
)
from app.services.youtube_tokens import refresh_and_store_tokens

logger = logging.getLogger(__name__)


class SyncJobError(Exception):
    """A sync attempt failed. ``code`` is a short, safe, storable error code."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class SyncResult:
    posts: int
    metrics: int


def classify_error(exc: BaseException) -> SyncJobError:
    """Map any exception to a safe error code and a retry decision.

    Nothing from the exception's message is kept. Order matters: specific
    subclasses must be checked before their bases.
    """
    if isinstance(exc, SyncJobError):
        return exc
    if isinstance(exc, (YouTubeReauthorizationRequiredError, TokensNotStoredError)):
        # Missing or revoked credentials: only the user reconnecting can fix this.
        # KeyError/IndexError are LookupErrors too, so LookupError is NOT matched here.
        return SyncJobError("reauthorization_required", retryable=False)
    if isinstance(exc, AdapterPermissionError):
        return SyncJobError("permission_denied", retryable=False)
    if isinstance(exc, AdapterAuthError):
        return SyncJobError("auth_failed", retryable=False)
    if isinstance(exc, AdapterRateLimitError):
        return SyncJobError("rate_limited", retryable=True)
    if isinstance(exc, AdapterError):
        return SyncJobError("youtube_unavailable", retryable=True)
    if isinstance(exc, YouTubePermanentRefreshError):
        # Google rejected the refresh itself; retrying cannot change the answer.
        return SyncJobError("token_refresh_rejected", retryable=False)
    if isinstance(exc, YouTubeOAuthError):
        # Includes YouTubeTransientRefreshError and malformed 200 responses.
        return SyncJobError("token_refresh_failed", retryable=True)
    if isinstance(exc, (TokenEncryptionConfigError, InvalidToken, OAuthConfigError)):
        return SyncJobError("server_configuration_error", retryable=False)
    if isinstance(exc, SocialAccountNotFoundError):
        return SyncJobError("account_not_found", retryable=False)
    if isinstance(exc, APIError):
        return SyncJobError("database_error", retryable=True)
    if isinstance(exc, httpx.HTTPError):
        return SyncJobError("network_error", retryable=True)
    return SyncJobError("internal_error", retryable=False)


async def _fetch_youtube_data(account_id: str, limit: int) -> tuple[list[dict], dict[str, dict]]:
    """Fetch recent posts and their metrics, refreshing the access token once on a 401."""
    try:
        stored = await get_tokens_for_adapter(account_id)
    except (KeyError, IndexError):
        # LookupError subclasses, but a malformed row is a bug, not "no tokens".
        raise
    except LookupError:
        # TokensNotStoredError (and the bare LookupError older code raised).
        raise SyncJobError("reauthorization_required", retryable=False) from None

    access = stored["access"]
    adapter = YouTubeAdapter()

    for attempt in range(2):
        try:
            posts = list(await adapter.fetch_posts(access, limit=limit))
            video_ids = [p["id"] for p in posts if isinstance(p.get("id"), str)]
            metrics = dict(await adapter.fetch_metrics(access, video_ids))
        except AdapterAuthError:
            if attempt == 1:
                raise
            # Only a genuine authentication failure triggers a refresh.
            access = await refresh_and_store_tokens(account_id)
        else:
            return posts, metrics

    raise AdapterAuthError("unreachable")  # pragma: no cover


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _build_post_rows(account_id: str, posts: list[dict]) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for post in posts:
        video_id = post.get("id")
        if not isinstance(video_id, str) or not video_id.strip():
            continue
        title = _text(post.get("title"))
        description = _text(post.get("description"))
        content = f"{title}\n\n{description}" if title and description else (title or description)
        rows[video_id] = {
            "social_account_id": account_id,
            "platform_post_id": video_id,
            "content": content,
            "post_type": "video",
            "published_at": post.get("published_at"),
        }
        if is_verified_youtube_publication("youtube", post):
            rows[video_id]["status"] = "published"
    return list(rows.values())


def _build_metric_rows(
    post_ids: dict[str, str],
    metrics: dict[str, dict],
    snapshot_iso: str,
) -> list[dict[str, Any]]:
    rows = []
    for video_id, values in metrics.items():
        post_id = post_ids.get(video_id)
        if post_id is None or not isinstance(values, dict):
            continue
        normalized = normalize_metrics("youtube", video_id, values).to_dict()
        metric_snapshot = build_metric_snapshot(normalized)
        rows.append(
            {
                "post_id": post_id,
                **legacy_metric_columns(metric_snapshot),
                "recorded_at": snapshot_iso,
                "metric_snapshot": metric_snapshot,
            }
        )
    return rows


def _snapshot_iso(value: object) -> str:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.isoformat()


def _load_post_ids(client: Client, account_id: str, video_ids: list[str]) -> dict[str, str]:
    if not video_ids:
        return {}
    rows = (
        client.table("posts")
        .select("id,platform_post_id")
        .eq("social_account_id", account_id)
        .in_("platform_post_id", video_ids)
        .execute()
        .data
        or []
    )
    return {str(r["platform_post_id"]): str(r["id"]) for r in rows}


def run_youtube_sync(
    client: Client,
    job: dict[str, Any],
    *,
    ensure_lease: Callable[[], None] | None = None,
) -> SyncResult:
    """Run one attempt for a sync job. Raises SyncJobError on any failure.

    The job row supplies the account and the snapshot time, which is fixed at
    dispatch so retries write to the same metric rows.

    ``ensure_lease`` (the worker passes its heartbeat's check) is called before
    each database write and raises LeaseLostError if the worker no longer owns
    the job, which then propagates unclassified so nothing more is written.
    """
    account_id = str(job["social_account_id"])
    try:
        snapshot_iso = _snapshot_iso(job["snapshot_at"])
        posts, metrics = asyncio.run(
            _fetch_youtube_data(account_id, settings.youtube_sync_post_limit)
        )

        post_rows = _build_post_rows(account_id, posts)
        if ensure_lease is not None:
            ensure_lease()
        upsert_ingested_posts(client, post_rows)

        post_ids = _load_post_ids(client, account_id, [r["platform_post_id"] for r in post_rows])
        metric_rows = _build_metric_rows(post_ids, metrics, snapshot_iso)
        if ensure_lease is not None:
            ensure_lease()
        if metric_rows:
            client.table("post_metrics").upsert(
                metric_rows, on_conflict="post_id,recorded_at"
            ).execute()
    except LeaseLostError:
        raise
    except Exception as exc:  # noqa: BLE001 - every failure is mapped to a safe error code
        error = classify_error(exc)
        # Exception type and code only: messages can contain sensitive data.
        logger.warning("YouTube sync attempt failed: %s -> %s", type(exc).__name__, error.code)
        raise error from None

    return SyncResult(posts=len(post_rows), metrics=len(metric_rows))
