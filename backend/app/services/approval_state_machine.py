
"""Draft approval lifecycle service.

All state changes are delegated to the PostgreSQL RPC so that
draft updates, approval decisions, and audit entries are atomic.
"""

from typing import Any
from uuid import UUID

from supabase import Client

DRAFT_STATUSES = (
    "draft",
    "awaiting_approval",
    "approved",
    "scheduled",
    "publishing",
    "published",
    "failed",
    "rejected",
    "rescheduled",
    "discarded",
)


def transition_draft_status(
    client: Client,
    *,
    workspace_id: UUID,
    draft_id: UUID,
    to_status: str,
    actor_id: UUID | None,
    comment: str | None = None,
) -> dict[str, Any]:
    """Transition a draft using the atomic database function."""

    if to_status not in DRAFT_STATUSES:
        raise ValueError(f"Unsupported draft status: {to_status}")

    response = client.rpc(
        "transition_draft_status",
        {
            "p_workspace_id": str(workspace_id),
            "p_draft_id": str(draft_id),
            "p_to_status": to_status,
            "p_actor_id": str(actor_id) if actor_id else None,
            "p_comment": comment,
        },
    ).execute()

    if not isinstance(response.data, dict):
         raise TypeError("The transition function returned an invalid response.")
    return response.data
