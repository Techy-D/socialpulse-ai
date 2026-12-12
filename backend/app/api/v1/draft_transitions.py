
"""Workspace-scoped draft lifecycle endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import get_current_user, require_workspace
from app.db.supabase_client import get_supabase_client
from app.services.approval_state_machine import (
    DRAFT_STATUSES,
    transition_draft_status,
)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/drafts",
    tags=["draft-transitions"],
)


class DraftTransitionRequest(BaseModel):
    """Requested draft lifecycle transition."""

    model_config = ConfigDict(extra="forbid")

    to_status: str = Field(min_length=1, max_length=40)
    comment: str | None = Field(default=None, max_length=2000)


class DraftTransitionResponse(BaseModel):
    """Result of a successful draft lifecycle transition."""

    draft_id: UUID
    workspace_id: UUID
    from_status: str
    to_status: str
    actor_role: str
    approval_id: UUID | None = None
    updated_at: str


@router.post(
    "/{draft_id}/transitions",
    response_model=DraftTransitionResponse,
    status_code=status.HTTP_200_OK,
)
def transition_draft(
    draft_id: UUID,
    payload: DraftTransitionRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
) -> DraftTransitionResponse:
    """Transition a draft and record its approval/audit changes."""

    if payload.to_status not in DRAFT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported draft status.",
        )

    try:
        result = transition_draft_status(
            get_supabase_client(),
            workspace_id=workspace_id,
            draft_id=draft_id,
            to_status=payload.to_status,
            actor_id=UUID(str(current_user["id"])),
            comment=payload.comment,
        )
        return DraftTransitionResponse.model_validate(result)

    except APIError as exc:
        code = getattr(exc, "code", None)

        if code == "42501":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this transition.",
            ) from exc

        if code == "P0002":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Draft not found in this workspace.",
            ) from exc

        if code == "P0001":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested draft transition is not allowed.",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The draft transition could not be completed.",
        ) from exc

    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The draft transition could not be completed.",
        ) from exc
        
        