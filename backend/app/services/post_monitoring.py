"""Explicitly invoked, workspace-scoped post metric snapshot collection."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from postgrest.exceptions import APIError

from app.adapters.errors import AdapterError, UnsupportedOperationError
from app.adapters.publication import PublicationVerification
from app.adapters.youtube import YouTubeAdapter
from app.analytics.metric_snapshot import build_metric_snapshot, legacy_metric_columns
from app.analytics.normalizer import normalize_metrics
from app.db.supabase_client import get_supabase_client
from app.services.token_store import get_tokens_for_adapter

_POST_FIELDS = "id,social_account_id,platform_post_id,status,published_at"
_PAGE_SIZE = 500
logger = logging.getLogger(__name__)
_PERSISTENCE_ERRORS = (APIError, httpx.HTTPError, RuntimeError, TimeoutError, OSError)


class MonitoringRepository(Protocol):
    """Workspace-scoped candidate selection and immutable snapshot persistence."""

    def list_candidates(self, workspace_id: str) -> list[dict[str, Any]]: ...

    def persist_snapshots(
        self, workspace_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, str]]: ...


class MonitoringProvider(Protocol):
    async def verify_publication(
        self, platform: str, access_token: str, post_ids: Sequence[str]
    ) -> Mapping[str, PublicationVerification]: ...

    async def fetch_metrics(
        self, platform: str, access_token: str, post_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, Any]]: ...


class SupabaseMonitoringRepository:
    """Read posts through workspace-owned social accounts; write snapshots only."""

    def __init__(self, client: Any, *, page_size: int = _PAGE_SIZE) -> None:
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        self.client = client
        self.page_size = page_size

    def list_candidates(self, workspace_id: str) -> list[dict[str, Any]]:
        accounts = []
        account_cursor: str | None = None
        while True:
            query = (
                self.client.table("social_accounts")
                .select("id,platform")
                .eq("workspace_id", workspace_id)
                .order("id")
                .limit(self.page_size)
            )
            if account_cursor is not None:
                query = query.gt("id", account_cursor)
            page = query.execute().data or []
            if not page:
                break
            accounts.extend(page)
            next_cursor = page[-1].get("id")
            if not isinstance(next_cursor, str) or next_cursor == account_cursor:
                raise RuntimeError("account cursor did not advance")
            account_cursor = next_cursor
        candidates: list[dict[str, Any]] = []
        for account in accounts:
            account_id = account.get("id")
            platform = account.get("platform")
            if not isinstance(account_id, str) or not isinstance(platform, str):
                continue

            cursor: str | None = None
            while True:
                query = (
                    self.client.table("posts")
                    .select(_POST_FIELDS)
                    .eq("social_account_id", account_id)
                    .eq("status", "published")
                    .order("id")
                    .limit(self.page_size)
                )
                if cursor is not None:
                    query = query.gt("id", cursor)
                rows = query.execute().data or []
                if not rows:
                    break
                for row in rows:
                    candidates.append({**row, "platform": platform})
                next_cursor = rows[-1].get("id")
                if not isinstance(next_cursor, str) or next_cursor == cursor:
                    raise RuntimeError("post candidate cursor did not advance")
                cursor = next_cursor

        return candidates

    def persist_snapshots(
        self, workspace_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, str]]:
        """Recheck ownership, persist immutable rows, and report each post independently.

        The service-role RPC locks the post and account before checking ownership
        and inserting. Database execution and lock behavior require PostgreSQL validation.
        """
        outcomes: list[dict[str, str]] = []
        for source in rows:
            row = dict(source)
            post_id = row.get("post_id")
            account_id = row.get("social_account_id")
            provider_id = row.get("platform_post_id")
            if (not isinstance(post_id, str) or not isinstance(account_id, str)
                or not isinstance(provider_id, str) or not provider_id.strip()):
                outcomes.append({"post_id": str(post_id or ""), "status": "skipped", "reason": "ownership_context_missing"})
                continue
            try:
                # The RPC locks and rechecks the relationship in the same transaction
                # as the immutable insert. Caller-supplied ownership is only a claim.
                params = {
                    "p_workspace_id": workspace_id,
                    "p_post_id": post_id,
                    "p_social_account_id": account_id,
                    "p_platform_post_id": provider_id,
                    "p_recorded_at": row["recorded_at"],
                    **{f"p_{field}": row.get(field) for field in
                       ("views", "likes", "comments", "shares", "reach", "impressions")},
                    "p_metric_snapshot": row.get("metric_snapshot"),
                }
                result = self.client.rpc("persist_post_metric_snapshot", params).execute().data
                if isinstance(result, list) and len(result) == 1:
                    result = result[0]
                allowed = {
                    ("persisted", "verified_write"), ("persisted", "identical_replay"),
                    ("conflict", "snapshot_identity_conflict"),
                    ("skipped", "post_account_changed"),
                    ("skipped", "workspace_ownership_changed"), ("skipped", "post_ineligible"),
                    ("skipped", "provider_post_id_changed"),
                    ("failed", "invalid_snapshot"), ("failed", "persistence_unconfirmed"),
                }
                if (not isinstance(result, Mapping)
                    or not isinstance(result.get("status"), str)
                    or not isinstance(result.get("reason"), str)
                    or (result["status"], result["reason"]) not in allowed):
                    outcomes.append({"post_id": post_id, "status": "failed", "reason": "persistence_unconfirmed"})
                else:
                    outcomes.append({"post_id": post_id, "status": result["status"], "reason": result["reason"]})
            except _PERSISTENCE_ERRORS as exc:
                # Keep provider payloads and raw database messages out of logs/results.
                logger.warning("Post metric persistence failed (%s)", type(exc).__name__)
                outcomes.append({"post_id": post_id, "status": "failed", "reason": "database_error"})
        return outcomes


class AdapterMonitoringProvider:
    """Current publication verification and metrics; only YouTube is supported."""

    def __init__(self, youtube_adapter: YouTubeAdapter | None = None) -> None:
        self.youtube_adapter = youtube_adapter or YouTubeAdapter()

    async def verify_publication(
        self, platform: str, access_token: str, post_ids: Sequence[str]
    ) -> Mapping[str, PublicationVerification]:
        if platform.lower() == "youtube":
            return await self.youtube_adapter.verify_publication(access_token, post_ids)
        return {
            post_id: PublicationVerification(False, "unsupported_platform")
            for post_id in post_ids
        }

    async def fetch_metrics(
        self, platform: str, access_token: str, post_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, Any]]:
        if platform.lower() != "youtube":
            raise UnsupportedOperationError("metric monitoring is unsupported for this platform")
        return await self.youtube_adapter.fetch_metrics(access_token, post_ids)


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _snapshot_time(value: datetime | None) -> str:
    if value is None:
        return datetime.now(UTC).isoformat()
    if value.tzinfo is None:
        raise ValueError("snapshot_at must be timezone-aware")
    return value.astimezone(UTC).isoformat()


async def monitor_workspace_posts(
    workspace_id: str,
    *,
    repository: MonitoringRepository | None = None,
    provider: MonitoringProvider | None = None,
    token_getter=get_tokens_for_adapter,
    snapshot_at: datetime | None = None,
) -> dict[str, Any]:
    """Verify current eligibility and persist one idempotent snapshot timestamp.

    The Celery monitoring task invokes this service. Callers retrying a run
    must reuse ``snapshot_at`` to preserve the snapshot identity.
    """
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("workspace_id must be a non-empty string")
    repository = repository or SupabaseMonitoringRepository(get_supabase_client())
    provider = provider or AdapterMonitoringProvider()
    recorded_at = _snapshot_time(snapshot_at)
    candidates = repository.list_candidates(workspace_id)

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    outcomes: list[dict[str, str]] = []
    now = datetime.now(UTC)
    for candidate in candidates:
        post_id = candidate.get("id")
        account_id = candidate.get("social_account_id")
        platform_post_id = candidate.get("platform_post_id")
        platform = candidate.get("platform")
        published_at = _parse_timestamp(candidate.get("published_at"))
        if (
            not isinstance(post_id, str)
            or not isinstance(account_id, str)
            or not isinstance(platform_post_id, str)
            or not platform_post_id.strip()
            or candidate.get("status") != "published"
            or published_at is None
            or published_at > now
        ):
            outcomes.append({"post_id": str(post_id or ""), "status": "ineligible", "reason": "invalid_historical_record"})
            continue
        if not isinstance(platform, str):
            outcomes.append({"post_id": post_id, "status": "ineligible", "reason": "unknown_platform"})
            continue
        if platform.lower() != "youtube":
            outcomes.append({"post_id": post_id, "status": "unsupported", "reason": "unsupported_platform"})
            continue
        grouped[(account_id, platform.lower())].append(candidate)

    snapshot_rows: list[dict[str, Any]] = []
    collection_by_post: dict[str, tuple[str, str]] = {}
    verified_count = 0
    for (account_id, platform), rows in grouped.items():
        try:
            tokens = await token_getter(account_id)
        except (LookupError, AdapterError, httpx.HTTPError, RuntimeError):
            for row in rows:
                outcomes.append({"post_id": row["id"], "status": "verification_failed", "reason": "credentials_unavailable"})
            continue
        access_token = tokens.get("access") if isinstance(tokens, dict) else None
        if not isinstance(access_token, str) or not access_token:
            for row in rows:
                outcomes.append({"post_id": row["id"], "status": "verification_failed", "reason": "credentials_unavailable"})
            continue

        ids = [row["platform_post_id"] for row in rows]
        try:
            verification = await provider.verify_publication(platform, access_token, ids)
        except AdapterError:
            for row in rows:
                outcomes.append({"post_id": row["id"], "status": "verification_failed", "reason": "provider_verification_failed"})
            continue

        eligible_rows: list[dict[str, Any]] = []
        for row in rows:
            result = verification.get(row["platform_post_id"])
            if not isinstance(result, PublicationVerification) or not result.eligible:
                reason = result.reason if isinstance(result, PublicationVerification) else "unknown_state"
                outcomes.append({"post_id": row["id"], "status": "ineligible", "reason": reason})
                continue
            verified_at = _parse_timestamp(result.published_at)
            if verified_at is None or verified_at > now:
                outcomes.append({"post_id": row["id"], "status": "ineligible", "reason": "invalid_verified_timestamp"})
                continue
            eligible_rows.append(row)

        verified_count += len(eligible_rows)
        if not eligible_rows:
            continue
        eligible_ids = [row["platform_post_id"] for row in eligible_rows]
        try:
            metrics = await provider.fetch_metrics(platform, access_token, eligible_ids)
        except AdapterError:
            metrics = None

        for row in eligible_rows:
            raw = metrics.get(row["platform_post_id"]) if isinstance(metrics, Mapping) else None
            if not isinstance(raw, Mapping):
                error_code = "provider_request_failed" if metrics is None else "metric_record_missing"
                metric_snapshot = build_metric_snapshot(
                    None, status="provider_error", error_code=error_code
                )
            else:
                normalized = normalize_metrics(platform, row["platform_post_id"], raw).to_dict()
                metric_snapshot = build_metric_snapshot(normalized)
            snapshot_rows.append(
                {
                    "post_id": row["id"],
                    "social_account_id": account_id,
                    "platform_post_id": row["platform_post_id"],
                    **legacy_metric_columns(metric_snapshot),
                    "recorded_at": recorded_at,
                    "metric_snapshot": metric_snapshot,
                }
            )
            collection_by_post[row["id"]] = (
                metric_snapshot["status"],
                metric_snapshot.get("error_code", "verified_public"),
            )

    try:
        persistence_results = repository.persist_snapshots(workspace_id, snapshot_rows) or []
    except _PERSISTENCE_ERRORS as exc:
        logger.warning("Post metric persistence batch failed (%s)", type(exc).__name__)
        persistence_results = []
    # A missing or malformed repository result is never evidence of a write.
    results_by_id = {
        result["post_id"]: result
        for result in persistence_results
        if isinstance(result, Mapping) and isinstance(result.get("post_id"), str)
    }
    for row in snapshot_rows:
        post_id = row["post_id"]
        result = results_by_id.get(
            post_id, {"post_id": post_id, "status": "failed", "reason": "persistence_unconfirmed"}
        )
        collection = collection_by_post[post_id]
        outcomes.append(
            {**result, "collection_status": collection[0], "collection_reason": collection[1]}
        )
    outcome_counts: dict[str, int] = {}
    for item in outcomes:
        status = item.get("status", "unknown")
        outcome_counts[status] = outcome_counts.get(status, 0) + 1
    return {
        "workspace_id": workspace_id,
        "recorded_at": recorded_at,
        "candidates": len(candidates),
        "verified_eligible": verified_count,
        "snapshots_submitted": len(snapshot_rows),
        "snapshots_persisted": sum(item.get("status") == "persisted" for item in outcomes),
        "snapshot_conflicts": sum(item.get("status") == "conflict" for item in outcomes),
        "snapshots_failed": sum(item.get("status") == "failed" for item in outcomes),
        "snapshots_skipped": sum(item.get("status") == "skipped" for item in outcomes),
        "provider_failures": sum(
            item.get("status") == "verification_failed" or item.get("collection_status") == "provider_error"
            for item in outcomes
        ),
        "outcome_counts": outcome_counts,
        "outcomes": outcomes,
    }
