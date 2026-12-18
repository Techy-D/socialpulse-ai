"""Synchronize Day 10 trend-product matches into persistent opportunities.

``trend_product_matches`` is rewritten by ``replace_trend_product_matches``, so
accept/reject decisions live on ``opportunities``. This service copies the
current ``match_score`` and ``match_reason`` onto opportunities and never
writes ``status``:

* New rows take the column default (``pending``).
* On conflict, PostgREST updates only the columns present in the payload, and
  ``status`` is never in it, so existing decisions are always preserved.

Opportunities whose match has disappeared are kept (with their last score and
reason): deleting them would discard decisions.

Synchronization is idempotent: unchanged rows are not written, and the upsert
is keyed by ``(workspace_id, product_id, trend_id)``. Writes are chunked, so a
failure part-way leaves earlier chunks stored; re-running completes the work.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import httpx
from postgrest.exceptions import APIError

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
WRITE_CHUNK_SIZE = 100

_MATCH_COLUMNS = "workspace_id,trend_id,product_id,match_score,match_reason"
_OPPORTUNITY_COLUMNS = "workspace_id,trend_id,product_id,match_score,match_reason"
_DATABASE_ERRORS = (RuntimeError, APIError, httpx.HTTPError)

_Key = tuple[str, str]  # (product_id, trend_id)


class OpportunityServiceError(RuntimeError):
    """Raised when opportunities cannot be synchronized."""


class OpportunityValidationError(ValueError):
    """Raised when the caller passes an invalid identifier."""


@dataclass(frozen=True, slots=True)
class OpportunitySyncResult:
    workspace_id: str
    product_id: str | None
    matches_read: int
    created: int
    updated: int
    unchanged: int


@dataclass(frozen=True, slots=True)
class _Match:
    product_id: str
    trend_id: str
    match_score: float | int | None
    match_reason: str | None


def _uuid(value: UUID | str, name: str) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise OpportunityValidationError(f"{name} must be a valid UUID.") from None


def _rows(query: Any) -> list[dict[str, Any]]:
    """Execute a Supabase query and validate its response."""
    data = getattr(query.execute(), "data", None)

    if data is None:
        return []

    if not isinstance(data, list):
        raise OpportunityServiceError("Unexpected database response.")

    return [row for row in data if isinstance(row, dict)]


def _load_pages(query_factory: Any) -> list[dict[str, Any]]:
    """Load a stable, ordered result set in bounded pages."""
    results: list[dict[str, Any]] = []
    start = 0

    while True:
        page = _rows(
            query_factory()
            .order("trend_id")
            .order("product_id")
            .range(start, start + PAGE_SIZE - 1)
        )
        results.extend(page)

        if len(page) < PAGE_SIZE:
            return results

        start += PAGE_SIZE


def _valid_score(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and 0 <= value <= 1


def _same_score(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except InvalidOperation:
        return False


def _normalize_match(row: dict[str, Any], workspace_id: str) -> _Match | None:
    """Return a validated match, or None for a row that must be ignored."""
    try:
        # Defense in depth: a row must belong to the requested workspace.
        if str(UUID(str(row["workspace_id"]))) != workspace_id:
            return None
        product_id = str(UUID(str(row["product_id"])))
        trend_id = str(UUID(str(row["trend_id"])))
    except (KeyError, ValueError, TypeError):
        return None

    score = row.get("match_score")
    reason = row.get("match_reason")

    if not _valid_score(score) or not (reason is None or isinstance(reason, str)):
        return None

    return _Match(product_id, trend_id, score, reason)


def _load_matches(client: Any, workspace_id: str, product_id: str | None) -> dict[_Key, _Match]:
    def query() -> Any:
        q = client.table("trend_product_matches").select(_MATCH_COLUMNS)
        q = q.eq("workspace_id", workspace_id)
        return q.eq("product_id", product_id) if product_id else q

    matches: dict[_Key, _Match] = {}
    skipped = 0

    for row in _load_pages(query):
        match = _normalize_match(row, workspace_id)
        if match is None or (product_id and match.product_id != product_id):
            skipped += 1
            continue
        matches[(match.product_id, match.trend_id)] = match

    if skipped:
        logger.warning(
            "Ignored invalid trend-product match rows",
            extra={"workspace_id": workspace_id, "skipped": skipped},
        )

    return matches


def _load_existing(client: Any, workspace_id: str, product_id: str | None) -> dict[_Key, _Match]:
    def query() -> Any:
        q = client.table("opportunities").select(_OPPORTUNITY_COLUMNS)
        q = q.eq("workspace_id", workspace_id)
        return q.eq("product_id", product_id) if product_id else q

    existing: dict[_Key, _Match] = {}

    for row in _load_pages(query):
        try:
            if str(UUID(str(row["workspace_id"]))) != workspace_id:
                continue
            key_product = str(UUID(str(row["product_id"])))
            key_trend = str(UUID(str(row["trend_id"])))
        except (KeyError, ValueError, TypeError):
            continue

        existing[(key_product, key_trend)] = _Match(
            key_product, key_trend, row.get("match_score"), row.get("match_reason")
        )

    return existing


def _chunks(values: Sequence[dict[str, Any]], size: int) -> Iterator[Sequence[dict[str, Any]]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def sync_opportunities(
    client: Any,
    workspace_id: UUID | str,
    product_id: UUID | str | None = None,
) -> OpportunitySyncResult:
    """Create or refresh opportunities from the workspace's current matches.

    Args:
        client: Supabase client (service role), as used by the other services.
        workspace_id: Workspace whose matches are synchronized.
        product_id: Optionally limit synchronization to one product.

    Raises:
        OpportunityValidationError: An identifier is not a valid UUID.
        OpportunityServiceError: Storage could not be read or written.
    """
    workspace = _uuid(workspace_id, "workspace_id")
    product = _uuid(product_id, "product_id") if product_id is not None else None

    try:
        matches = _load_matches(client, workspace, product)
        existing = _load_existing(client, workspace, product)

        now = datetime.now(UTC).isoformat()
        payload: list[dict[str, Any]] = []
        created = updated = unchanged = 0

        for key, match in matches.items():
            current = existing.get(key)

            if current is None:
                created += 1
            elif _same_score(current.match_score, match.match_score) and (
                current.match_reason == match.match_reason
            ):
                unchanged += 1
                continue
            else:
                updated += 1

            # "status" is intentionally absent: inserts use the default
            # ('pending') and conflicts never touch an existing decision.
            payload.append(
                {
                    "workspace_id": workspace,
                    "product_id": match.product_id,
                    "trend_id": match.trend_id,
                    "match_score": match.match_score,
                    "match_reason": match.match_reason,
                    "updated_at": now,
                }
            )

        for chunk in _chunks(payload, WRITE_CHUNK_SIZE):
            client.table("opportunities").upsert(
                list(chunk), on_conflict="workspace_id,product_id,trend_id"
            ).execute()

    except OpportunityServiceError:
        raise
    except _DATABASE_ERRORS as exc:
        # Log only the type: messages can carry request details.
        logger.warning(
            "Opportunity synchronization failed (%s) for workspace %s",
            type(exc).__name__,
            workspace,
        )
        raise OpportunityServiceError("Opportunities could not be synchronized.") from exc

    logger.info(
        "Opportunity synchronization completed",
        extra={
            "workspace_id": workspace,
            "matches": len(matches),
            "opportunities_created": created,
            "updated": updated,
        },
    )

    return OpportunitySyncResult(
        workspace_id=workspace,
        product_id=product,
        matches_read=len(matches),
        created=created,
        updated=updated,
        unchanged=unchanged,
    )
