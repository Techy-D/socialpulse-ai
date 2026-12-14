"""Persist keyword-level trend collection status to Supabase."""

from __future__ import annotations

from typing import Any

from supabase import Client


def persist_trend_status(
    client: Client,
    *,
    workspace_id: str,
    collection: dict[str, Any],
    region: str = "IN",
) -> int:
    """Insert one keyword-level collection status row.

    Historical observations and YouTube video metadata remain in the
    collector result; this table stores only supported status fields.
    """
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("workspace_id must be a non-empty string")

    required = ("source", "query", "checked_at", "status")
    if any(not collection.get(field) for field in required):
        raise ValueError("collection is missing required status fields")

    if collection["status"] not in {"checked", "failed"}:
        raise ValueError("status must be 'checked' or 'failed'")

    record = {
        "workspace_id": workspace_id,
        "keyword": collection["query"],
        "source": collection["source"],
        "region": region,
        "source_status": collection["status"],
        "checked_at": collection["checked_at"],
    }

    response = client.table("trends").insert(record).execute()
    return len(response.data or [])
