
"""Workspace-scoped publishing queue endpoints."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import (
    get_current_user,
    require_workspace,
    require_workspace_roles,
)
from app.db.supabase_client import get_supabase_client
from app.services.publishing_queue import (
    drop_scheduled_post,
    list_publishing_queue,
    reschedule_schedule,
)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/publishing-queue",
    tags=["publishing-queue"],
)

require_workspace_admin = require_workspace_roles("owner", "admin")

class RescheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheduled_at: datetime


class DropRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=2000)


def _map_database_error(exc: APIError) -> None:

    code = getattr(exc, "code", None)

    if code == "42501":
        raise HTTPException(403, "You do not have permission to perform this action.") from exc

    if code == "P0002":
        raise HTTPException(404, "Schedule not found in this workspace.") from exc

    if code == "P0001":
        raise HTTPException(409, "The requested queue operation is not allowed.") from exc

    raise HTTPException(503, "The publishing queue operation failed.") from exc

@router.post("/{schedule_id}/reschedule")
def reschedule_queue_item(
    schedule_id: UUID,
    payload: RescheduleRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace_admin)],
    current_user: Annotated[dict, Depends(get_current_user)],
):
    """Change the publishing time of an approved scheduled post."""

    scheduled_at = payload.scheduled_at

    if scheduled_at.tzinfo is None or scheduled_at.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail="scheduled_at must include a timezone.",
        )

    if scheduled_at.astimezone(UTC) <= datetime.now(UTC):
        raise HTTPException(
            status_code=422,
            detail="scheduled_at must be in the future.",
        )

    try:
        return reschedule_schedule(
            get_supabase_client(),
            workspace_id=workspace_id,
            schedule_id=schedule_id,
            scheduled_at=scheduled_at,
            actor_id=UUID(str(current_user["id"])),
        )
    except APIError as exc:
        _map_database_error(exc)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="The publishing queue operation failed.",
        ) from exc


@router.post("/{schedule_id}/drop")
def drop_queue_item(
    schedule_id: UUID,
    payload: DropRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
):
    """Discard a scheduled post."""

    try:
        return drop_scheduled_post(
            get_supabase_client(),
            workspace_id=workspace_id,
            schedule_id=schedule_id,
            actor_id=UUID(str(current_user["id"])),
            comment=payload.comment,
        )
    except APIError as exc:
        _map_database_error(exc)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="The publishing queue operation failed.",
        ) from exc


@router.get("")
def get_publishing_queue(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
    start_at: Annotated[datetime | None, Query()] = None,
    end_at: Annotated[datetime | None, Query()] = None,
    social_account_id: Annotated[UUID | None, Query()] = None,
    draft_status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """List scheduled posts in a workspace."""

    if start_at and (start_at.tzinfo is None or start_at.utcoffset() is None):
        raise HTTPException(422, "start_at must include a timezone.")

    if end_at and (end_at.tzinfo is None or end_at.utcoffset() is None):
        raise HTTPException(422, "end_at must include a timezone.")

    if start_at and end_at and start_at > end_at:
        raise HTTPException(422, "start_at must be before or equal to end_at.")

    allowed_statuses = {
        "approved",
        "scheduled",
        "publishing",
        "published",
        "failed",
    }
    if draft_status and draft_status not in allowed_statuses:
        raise HTTPException(422, "Unsupported draft status filter.")

    try:
        items = list_publishing_queue(
            get_supabase_client(),
            workspace_id=workspace_id,
            start_at=start_at,
            end_at=end_at,
            social_account_id=social_account_id,
            draft_status=draft_status,
            limit=limit,
            offset=offset,
        )

        return {
            "workspace_id": str(workspace_id),
            "items": items,
            "limit": limit,
            "offset": offset,
        }
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="The publishing queue could not be retrieved.",
        ) from exc
