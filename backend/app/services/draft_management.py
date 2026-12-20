"""Persistence and version-history operations for editable drafts."""

import json
from typing import Any
from uuid import UUID

from app.db.supabase_client import get_supabase_client

PAGE_DEFAULT = 50
PAGE_MAX = 100


def _decode_content(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise TypeError("Draft content must be a JSON object.")
    return value


def _rpc_data(response: Any) -> dict[str, Any]:
    if not isinstance(response.data, dict):
        raise TypeError("Draft database function returned an invalid response.")
    return response.data


def create_draft(
    *, workspace_id: UUID, actor_id: UUID, platform: str, content: dict[str, Any],
    trend_id: UUID | None = None, opportunity_id: UUID | None = None, reason: str | None = None,
) -> dict[str, Any]:
    """Create a draft and immutable version 1 in one database transaction."""
    response = get_supabase_client().rpc(
        "create_draft_with_version",
        {
            "p_workspace_id": str(workspace_id), "p_created_by": str(actor_id),
            "p_platform": platform, "p_content": json.dumps(content, ensure_ascii=False),
            "p_trend_id": str(trend_id) if trend_id else None,
            "p_change_reason": reason, "p_opportunity_id": str(opportunity_id) if opportunity_id else None,
        },
    ).execute()
    return _rpc_data(response)


def update_draft(
    *, workspace_id: UUID, draft_id: UUID, actor_id: UUID, content: dict[str, Any],
    change_type: str, expected_revision: int, reason: str | None = None,
    authorize_only: bool = False,
) -> dict[str, Any]:
    """Atomically append a version, increment revision, and replace content."""
    response = get_supabase_client().rpc(
        "update_draft_content_version",
        {
            "p_workspace_id": str(workspace_id), "p_draft_id": str(draft_id),
            "p_actor_id": str(actor_id), "p_content": json.dumps(content, ensure_ascii=False),
            "p_change_type": change_type, "p_expected_revision": expected_revision,
            "p_reason": reason, "p_authorize_only": authorize_only,
        },
    ).execute()
    return _rpc_data(response)


def authorize_draft_update(
    *, workspace_id: UUID, draft_id: UUID, actor_id: UUID, content: dict[str, Any],
    change_type: str, expected_revision: int,
) -> dict[str, Any]:
    """Ask the atomic update RPC to authorize without changing draft data."""
    return update_draft(
        workspace_id=workspace_id, draft_id=draft_id, actor_id=actor_id,
        content=content, change_type=change_type, expected_revision=expected_revision,
        authorize_only=True,
    )


def get_draft(*, workspace_id: UUID, draft_id: UUID) -> dict[str, Any] | None:
    rows = (get_supabase_client().table("drafts")
        .select("id,workspace_id,trend_id,platform,content,status,content_revision,created_at,updated_at")
        .eq("id", str(draft_id)).eq("workspace_id", str(workspace_id)).limit(1).execute().data) or []
    if len(rows) > 1:
        raise RuntimeError("Draft identity returned multiple rows.")
    return rows[0] if rows else None


def list_versions(
    *, workspace_id: UUID, draft_id: UUID, limit: int = PAGE_DEFAULT,
    before_version: int | None = None,
) -> list[dict[str, Any]]:
    if not 1 <= limit <= PAGE_MAX or (before_version is not None and before_version < 1):
        raise ValueError("Version history pagination is out of range.")
    query = (get_supabase_client().table("draft_versions")
        .select("id,workspace_id,draft_id,version_number,content,actor_id,change_type,reason,created_at")
        .eq("workspace_id", str(workspace_id)).eq("draft_id", str(draft_id))
        .order("version_number", desc=True))
    if before_version is not None:
        query = query.lt("version_number", before_version)
    rows = (query.range(0, limit - 1).execute().data) or []
    return rows


def compare_versions(*, workspace_id: UUID, draft_id: UUID, first: int, second: int) -> dict[str, Any]:
    if first == second or first < 1 or second < 1:
        raise ValueError("Two distinct positive version numbers are required.")
    rows = (get_supabase_client().table("draft_versions")
        .select("draft_id,workspace_id,version_number,content,created_at")
        .eq("workspace_id", str(workspace_id)).eq("draft_id", str(draft_id))
        .in_("version_number", [first, second]).execute().data) or []
    by_number = {row.get("version_number"): row for row in rows if isinstance(row, dict)}
    if set(by_number) != {first, second}:
        raise LookupError("One or both versions were not found for this draft.")
    return {"draft_id": str(draft_id), "workspace_id": str(workspace_id),
        "from_version": by_number[first], "to_version": by_number[second]}
