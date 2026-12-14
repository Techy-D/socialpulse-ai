
"""Workspace-scoped publishing queue operations."""

from datetime import datetime
from typing import Any
from uuid import UUID

from supabase import Client


def reschedule_schedule(
    client: Client,
    *,
    workspace_id: UUID,
    schedule_id: UUID,
    scheduled_at: datetime,
    actor_id: UUID,
) -> dict[str, Any]:
    """Reschedule a post without changing its approval state."""

    response = client.rpc(
        "reschedule_schedule",
        {
            "p_workspace_id": str(workspace_id),
            "p_schedule_id": str(schedule_id),
            "p_scheduled_at": scheduled_at.isoformat(),
            "p_actor_id": str(actor_id),
        },
    ).execute()

    if not isinstance(response.data, dict):
        raise TypeError("Reschedule function returned an invalid response.")

    return response.data


def drop_scheduled_post(
    client: Client,
    *,
    workspace_id: UUID,
    schedule_id: UUID,
    actor_id: UUID,
    comment: str | None = None,
) -> dict[str, Any]:
    """Discard a scheduled post and remove its schedule."""

    response = client.rpc(
        "drop_scheduled_post",
        {
            "p_workspace_id": str(workspace_id),
            "p_schedule_id": str(schedule_id),
            "p_actor_id": str(actor_id),
            "p_comment": comment,
        },
    ).execute()

    if not isinstance(response.data, dict):
        raise TypeError("Drop function returned an invalid response.")

    return response.data


def list_publishing_queue(
    client: Client,
    *,
    workspace_id: UUID,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    social_account_id: UUID | None = None,
    draft_status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List schedules and their draft details for one workspace."""

    query = (
        client.table("schedules")
        .select("*")
        .eq("workspace_id", str(workspace_id))
    )

    if start_at:
        query = query.gte("scheduled_at", start_at.isoformat())

    if end_at:
        query = query.lte("scheduled_at", end_at.isoformat())

    if social_account_id:
        query = query.eq("social_account_id", str(social_account_id))

    if draft_status:
        drafts_response = (
            client.table("drafts")
            .select("id")
            .eq("workspace_id", str(workspace_id))
            .eq("status", draft_status)
            .execute()
        )
        draft_rows = drafts_response.data or []
        draft_ids = [row["id"] for row in draft_rows]

        if not draft_ids:
            return []

        query = query.in_("draft_id", draft_ids)

    response = (
        query.order("scheduled_at")
        .range(offset, offset + limit - 1)
        .execute()
    )

    schedules = response.data or []
    if not schedules:
        return []

    draft_ids = list({row["draft_id"] for row in schedules})

    drafts_response = (
        client.table("drafts")
        .select("id,platform,content,status,created_at,updated_at")
        .eq("workspace_id", str(workspace_id))
        .in_("id", draft_ids)
        .execute()
    )

    drafts_by_id = {
        row["id"]: row for row in (drafts_response.data or [])
    }

    results = []
    for schedule in schedules:
        draft = drafts_by_id.get(schedule["draft_id"])
        if draft is not None:
            results.append(
                {
                    **schedule,
                    "draft": draft,
                }
            )

    return results
