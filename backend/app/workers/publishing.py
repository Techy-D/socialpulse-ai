"""Dormant, explicitly invoked per-schedule publishing and retry tasks."""

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from postgrest.exceptions import APIError

from app.adapters.errors import AdapterError, AdapterRateLimitError, UnsupportedOperationError
from app.adapters.mock.linkedin import LinkedInMockAdapter
from app.core.config import settings
from app.services.scheduled_publishing import (
    claim_schedule,
    finish_schedule,
    get_retry_state,
    retry_schedule,
)
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def _retry_delay(attempt: int) -> float:
    ceiling = min(600, 30 * 2 ** max(0, attempt - 1))
    return secrets.SystemRandom().uniform(ceiling / 2, ceiling)


def _parse_retry_time(value: Any) -> datetime | None:
    """Parse a timezone-aware timestamp; malformed timestamps fail closed."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def execute_schedule(schedule_id: str, *, adapter_factory=None, claim_fn=claim_schedule,
                     finish_fn=finish_schedule, retry_fn=retry_schedule) -> dict[str, Any] | None:
    claimed = claim_fn(schedule_id)
    if not claimed:
        return None
    token = claimed["lease_token"]
    if claimed.get("platform") != "linkedin":
        finish_fn(schedule_id, token, error_code="unsupported_platform")
        return {"status": "failed", "error_code": "unsupported_platform"}
    if adapter_factory is None:
        raise RuntimeError("An explicit LinkedIn mock adapter factory is required.")
    try:
        from app.llm.schemas.content_generation import LinkedInDraft
        content = LinkedInDraft.model_validate(claimed["content"]).model_dump(mode="json")
        result = asyncio.run(adapter_factory({}).publish("mock", content))
        if not isinstance(result.get("id"), str) or not result["id"]:
            raise AdapterError("invalid_provider_result")
        try:
            finish_fn(schedule_id, token, provider_post_id=result["id"],
                      published_url=f"https://www.linkedin.com/feed/update/{result['id']}/")
        except (APIError, httpx.HTTPError, TimeoutError, OSError, RuntimeError, TypeError, ValueError):
            # Provider success with failed persistence is ambiguous. Never retry
            # this publication automatically or log the exception/token.
            logger.warning(
                "Mock publication succeeded but result persistence failed; reconciliation is required"
            )
            return {"status": "persistence_pending", "provider_post_id": result["id"]}
        return {"status": "published", "provider_post_id": result["id"]}
    except AdapterRateLimitError:
        attempts = int(claimed.get("attempts", 1))
        if attempts < settings.youtube_sync_max_retries + 1:
            delay = _retry_delay(attempts)
            finish_fn(schedule_id, token, error_code="rate_limited",
                      retry_at=datetime.now(UTC) + timedelta(seconds=delay))
            return {"status": "retry_scheduled", "delay_seconds": delay}
        finish_fn(schedule_id, token, error_code="retry_exhausted")
        return {"status": "failed", "error_code": "retry_exhausted"}
    except (AdapterError, UnsupportedOperationError, ValueError, TypeError):
        finish_fn(schedule_id, token, error_code="publication_failed")
        return {"status": "failed", "error_code": "publication_failed"}


def execute_retry(schedule_id: str, *, state_fn=get_retry_state, retry_fn=retry_schedule,
                  publish_fn=None) -> dict[str, Any]:
    """Consume one eligible persisted retry fence, then use the normal publish path."""
    try:
        state = state_fn(schedule_id)
    except (APIError, httpx.HTTPError, TimeoutError, OSError):
        return {"status": "retry_unavailable", "reason": "state_read_failed"}
    if not isinstance(state, dict):
        return {"status": "retry_unavailable", "reason": "schedule_or_fence_missing"}

    raw_token = state.get("lease_token")
    try:
        lease_token = str(UUID(str(raw_token)))
    except (ValueError, TypeError, AttributeError):
        return {"status": "retry_unavailable", "reason": "invalid_fencing_token"}

    # Only finish_scheduled_publication's retained failure fence has NULL
    # expiry. Any other lease state is ambiguous and cannot be retried here.
    if state.get("lease_expires_at") is not None:
        return {"status": "retry_unavailable", "reason": "lease_requires_reconciliation"}

    retry_at = _parse_retry_time(state.get("next_attempt_at"))
    if retry_at is None:
        return {"status": "retry_unavailable", "reason": "invalid_retry_time"}
    if retry_at > datetime.now(UTC):
        return {"status": "retry_not_due"}

    try:
        attempts = int(state.get("attempts"))
    except (TypeError, ValueError):
        return {"status": "retry_unavailable", "reason": "invalid_attempt_count"}

    max_attempts = settings.youtube_sync_max_retries + 1
    if attempts < 1 or attempts >= max_attempts:
        return {"status": "retry_exhausted"}

    # The database RPC rechecks status, approval, due time, attempt budget and
    # the retained token atomically; only one concurrent invocation can consume it.
    try:
        transition = retry_fn(schedule_id, lease_token, max_attempts)
    except APIError as exc:
        outcome = {
            "40001": "retry_conflict",
            "P0001": "approval_rejected",
            "P0002": "schedule_missing",
        }.get(exc.code, "database_error")
        return {"status": outcome}
    except (httpx.HTTPError, TimeoutError, OSError):
        return {"status": "database_error"}
    if not isinstance(transition, dict) or transition.get("status") != "scheduled":
        return {"status": "database_error"}

    if publish_fn is None:
        publication = execute_schedule(
            schedule_id,
            adapter_factory=LinkedInMockAdapter,
        )
    else:
        publication = publish_fn(schedule_id)

    if publication is None:
        return {"status": "retry_scheduled_not_claimed"}
    if not isinstance(publication, dict):
        return {"status": "retry_publication_failed", "reason": "invalid_result"}
    if publication.get("status") == "published":
        return {
            "status": "retry_published",
            "provider_post_id": publication.get("provider_post_id"),
        }

    # Publication outcomes are generated locally by execute_schedule. Return
    # only stable allowlisted fields so unexpected details cannot leak through
    # the task result.
    publication_status = publication.get("status")
    if publication_status not in {
        "failed",
        "persistence_pending",
        "retry_scheduled",
    }:
        publication_status = "unknown"
    result = {
        "status": "retry_publication_failed",
        "publication_status": publication_status,
    }
    error_code = publication.get("error_code")
    if error_code in {"unsupported_platform", "retry_exhausted", "publication_failed"}:
        result["error_code"] = error_code
    return result


@celery_app.task(name="app.workers.publishing.publish_schedule")
def publish_schedule(schedule_id: str) -> dict[str, Any] | None:
    """Process one persisted schedule when an operator explicitly invokes it."""
    if not isinstance(schedule_id, str) or not schedule_id:
        raise ValueError("schedule_id must be a non-empty persisted identifier")
    # Deliberately explicit: this task never selects a live adapter or fallback.
    return execute_schedule(schedule_id, adapter_factory=LinkedInMockAdapter)


@celery_app.task(name="app.workers.publishing.retry_failed_schedule")
def retry_failed_schedule(schedule_id: str) -> dict[str, Any]:
    """Manually consume an eligible retry and run the normal claim/publish path."""
    if not isinstance(schedule_id, str) or not schedule_id:
        raise ValueError("schedule_id must be a non-empty persisted identifier")
    return execute_retry(schedule_id)
