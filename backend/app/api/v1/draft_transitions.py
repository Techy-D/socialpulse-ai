"""Workspace-scoped draft lifecycle endpoints."""

import asyncio
import logging
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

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
logger = logging.getLogger(__name__)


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
    graph_resume_status: Literal["not_applicable", "completed", "pending"] = "not_applicable"


def _recover_committed_transition(
    client,
    *,
    workspace_id: UUID,
    draft_id: UUID,
    actor_id: UUID,
    to_status: str,
) -> dict | None:
    """Return an audited terminal transition so a resume can be retried safely."""
    draft_rows = (
        client.table("drafts")
        .select("id,workspace_id,status,updated_at")
        .eq("id", str(draft_id))
        .eq("workspace_id", str(workspace_id))
        .limit(1)
        .execute()
        .data
    ) or []
    if len(draft_rows) != 1 or draft_rows[0].get("status") != to_status:
        return None

    audit_rows = (
        client.table("audit_logs")
        .select("id,workspace_id,actor_id,action,entity_type,entity_id,details,created_at")
        .eq("workspace_id", str(workspace_id))
        .eq("entity_type", "draft")
        .eq("entity_id", str(draft_id))
        .eq("action", "draft.status_changed")
        .order("created_at", desc=True)
        .order("id", desc=True)
        .limit(1)
        .execute()
        .data
    ) or []
    if len(audit_rows) != 1:
        return None
    audit = audit_rows[0]
    details = audit.get("details")
    if (
        str(audit.get("actor_id")) != str(actor_id)
        or not isinstance(details, dict)
        or details.get("to_status") != to_status
        or not isinstance(details.get("from_status"), str)
        or not isinstance(details.get("actor_role"), str)
    ):
        return None
    return {
        "workspace_id": str(workspace_id),
        "draft_id": str(draft_id),
        "from_status": details["from_status"],
        "to_status": to_status,
        "actor_role": details["actor_role"],
        "approval_id": details.get("approval_id"),
        "updated_at": audit.get("created_at") or draft_rows[0].get("updated_at"),
    }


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
        client = get_supabase_client()
        actor_id = UUID(str(current_user["id"]))
        draft_row = None
        if payload.to_status in {"approved", "rejected"}:
            rows = (
                client.table("drafts")
                .select("id,workspace_id,platform,content,status,content_revision")
                .eq("id", str(draft_id))
                .eq("workspace_id", str(workspace_id))
                .limit(1)
                .execute()
                .data
            ) or []
            if len(rows) > 1:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Draft identity could not be verified; approval was not applied.",
                )
            if rows:
                draft_row = rows[0]
        if payload.to_status == "approved":
            from app.agents.content_graph import (
                ComplianceCheckpointError,
                get_content_compliance_status,
            )

            try:
                if draft_row is not None and (
                    not isinstance(draft_row.get("content"), (dict, str))
                    or draft_row.get("platform") not in {"instagram", "youtube", "linkedin"}
                    or type(draft_row.get("content_revision", 1)) is not int
                    or draft_row.get("content_revision", 1) < 1
                ):
                    raise ComplianceCheckpointError("Persisted draft content or revision is invalid.")
                checks = asyncio.run(
                    get_content_compliance_status(
                        workspace_id=workspace_id,
                        draft_id=draft_id,
                        content_revision=(draft_row or {}).get("content_revision", 1),
                        persisted_content=(draft_row or {}).get("content"),
                        platform=(draft_row or {}).get("platform"),
                    )
                )
            except ComplianceCheckpointError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Draft compliance state could not be verified; approval was not applied.",
                ) from exc
            if checks is not None and checks.get("passed") is not True:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Draft has blocking compliance findings and cannot be approved.",
                )
        try:
            result = transition_draft_status(
                client,
                workspace_id=workspace_id,
                draft_id=draft_id,
                to_status=payload.to_status,
                actor_id=actor_id,
                comment=payload.comment,
            )
        except APIError as exc:
            code = getattr(exc, "code", None)
            if code != "P0001" or payload.to_status not in {"approved", "rejected"}:
                raise
            try:
                result = _recover_committed_transition(
                    client,
                    workspace_id=workspace_id,
                    draft_id=draft_id,
                    actor_id=actor_id,
                    to_status=payload.to_status,
                )
            except (
                APIError,
                httpx.HTTPError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ) as recovery_exc:
                logger.warning(
                    "Could not verify a previously committed draft transition",
                    extra={
                        "workspace_id": str(workspace_id),
                        "draft_id": str(draft_id),
                        "error_type": type(recovery_exc).__name__,
                    },
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="The transition may already be committed; its graph resume could not be verified. Retry this request.",
                ) from None
            if result is None:
                raise

        try:
            response = DraftTransitionResponse.model_validate(result)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The transition may be committed, but its response could not be validated. Verify persisted status before retrying.",
            ) from exc
        if (
            response.workspace_id != workspace_id
            or response.draft_id != draft_id
            or response.to_status != payload.to_status
        ):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The transition may be committed, but its returned identity or status did not match the request. Verify the persisted state before retrying.",
            )
        if response.to_status in {"approved", "rejected"}:
            from app.agents.content_graph import resume_content_graph

            try:
                resumed = asyncio.run(
                    resume_content_graph(
                        workspace_id=workspace_id,
                        draft_id=draft_id,
                        decision=response.to_status,
                        content_revision=(draft_row or {}).get("content_revision", 1),
                    )
                )
                response.graph_resume_status = (
                    "completed" if resumed is not None else "not_applicable"
                )
            except Exception as resume_exc:  # noqa: BLE001 - the RPC has committed; any resume failure is reported as pending.
                logger.warning(
                    "Draft transition committed; graph resume remains pending",
                    extra={
                        "workspace_id": str(workspace_id),
                        "draft_id": str(draft_id),
                        "error_type": type(resume_exc).__name__,
                    },
                )
                response.graph_resume_status = "pending"
        return response

    except HTTPException:
        raise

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
            detail="The transition outcome could not be confirmed; it may already be committed. Retry the same request to verify.",
        ) from exc
