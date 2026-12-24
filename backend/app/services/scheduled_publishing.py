"""Persistence helpers for explicitly invoked scheduled publishing tasks."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from app.db.supabase_client import get_supabase_client


def claim_schedule(schedule_id: str) -> dict[str, Any] | None:
    """Claim one due schedule through the atomic database RPC."""
    result = get_supabase_client().rpc(
        "claim_scheduled_publication", {"p_schedule_id": schedule_id, "p_lease_token": str(uuid4())}
    ).execute()
    return result.data if isinstance(result.data, dict) else None


def finish_schedule(schedule_id: str, lease_token: str, *, provider_post_id: str | None = None,
                    published_url: str | None = None, error_code: str | None = None,
                    retry_at: datetime | None = None) -> dict[str, Any]:
    """Persist a fenced publication outcome; errors are short safe codes."""
    result = get_supabase_client().rpc("finish_scheduled_publication", {
        "p_schedule_id": schedule_id, "p_lease_token": lease_token,
        "p_provider_post_id": provider_post_id, "p_published_url": published_url,
        "p_error_code": error_code,
        "p_retry_at": retry_at.astimezone(UTC).isoformat() if retry_at else None,
    }).execute()
    if not isinstance(result.data, dict):
        raise TypeError("Publication result RPC returned an invalid response.")
    return result.data


def get_retry_state(schedule_id: str) -> dict[str, Any] | None:
    """Read the retained retry fence and due time for a persisted schedule."""
    result = (
        get_supabase_client()
        .table("schedules")
        .select("lease_token, lease_expires_at, next_attempt_at, attempts")
        .eq("id", schedule_id)
        .maybe_single()
        .execute()
    )
    return result.data if isinstance(result.data, dict) else None


def retry_schedule(schedule_id: str, lease_token: str, max_attempts: int) -> dict[str, Any]:
    """Consume a retained failure fence after its retry time and reschedule."""
    result = get_supabase_client().rpc("retry_failed_publication", {
        "p_schedule_id": schedule_id, "p_lease_token": lease_token,
        "p_max_attempts": max_attempts,
    }).execute()
    if not isinstance(result.data, dict):
        raise TypeError("Retry RPC returned an invalid response.")
    return result.data
