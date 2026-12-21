"""Workspace-scoped draft editing and immutable version-history API."""

import asyncio
import json
import logging
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.auth import get_current_user, require_workspace
from app.db.supabase_client import get_supabase_client
from app.llm.brand_profile_service import BrandProfileError, build_brand_profile
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
    InstagramDraft,
    LinkedInDraft,
    YouTubeDraft,
)
from app.services import draft_management as service
from app.services.approval_state_machine import transition_draft_status

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/workspaces/{workspace_id}/drafts", tags=["draft-management"])

_DRAFT_MODELS = {"instagram": InstagramDraft, "youtube": YouTubeDraft, "linkedin": LinkedInDraft}


class SaveDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: Literal["instagram", "youtube", "linkedin"]
    content: dict[str, Any]
    review_context: ContentGenerationRequest | None = None
    trend_id: UUID | None = None
    opportunity_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=2000)


class UpdateDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: dict[str, Any] | None = None
    review_context: ContentGenerationRequest | None = None
    expected_revision: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=2000)


class ReviewDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_context: ContentGenerationRequest | None = None


class DraftManagementResponse(BaseModel):
    id: UUID
    workspace_id: UUID
    trend_id: UUID | None = None
    platform: Literal["instagram", "youtube", "linkedin"]
    content: dict[str, Any]
    status: str
    content_revision: int
    created_at: str | None = None
    updated_at: str | None = None


def _decode_content(value: Any, platform: str) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict) or platform not in _DRAFT_MODELS:
        raise ValueError("Draft content is malformed.")
    return _DRAFT_MODELS[platform].model_validate(value).model_dump(mode="json")


def _response(row: dict[str, Any]) -> DraftManagementResponse:
    return DraftManagementResponse.model_validate({
        **row, "content": _decode_content(row.get("content"), row.get("platform")),
        "content_revision": row.get("content_revision", 1),
    })


def _start_review(workspace_id: UUID, row: dict[str, Any], request: ContentGenerationRequest) -> None:
    from app.api.v1.opportunity_routes import (
        OpportunityDraftResponse,
        _initialize_draft_review_checkpoints,
    )

    draft = OpportunityDraftResponse.model_validate({**row, "content": _decode_content(row["content"], row["platform"]),
        "content_revision": row.get("content_revision", 1)})
    asyncio.run(_initialize_draft_review_checkpoints(workspace_id, request, [draft]))


def _trusted_review_context(
    workspace_id: UUID, draft_id: UUID | None, supplied: ContentGenerationRequest | None,
    opportunity_id: UUID | None = None,
) -> ContentGenerationRequest:
    """Use persisted opportunity context or replace user safety rules with stored rules."""
    client = get_supabase_client()
    links = []
    if opportunity_id is None and draft_id is not None:
        links = (client.table("opportunity_drafts").select("opportunity_id")
            .eq("workspace_id", str(workspace_id)).eq("draft_id", str(draft_id)).limit(2).execute().data) or []
    if len(links) > 1:
        raise RuntimeError("Draft has multiple opportunity links; review context is ambiguous.")
    linked_opportunity_id = opportunity_id or (UUID(links[0]["opportunity_id"]) if links else None)
    if linked_opportunity_id is not None:
        from app.api.v1.opportunity_routes import (
            _build_generation_request,
            _load_generation_context,
        )
        _, context = _load_generation_context(
            workspace_id, linked_opportunity_id, include_context_for_existing=True
        )
        return _build_generation_request(context)
    if supplied is None:
        raise ValueError("review_context is required for a draft without an opportunity.")
    profile = build_brand_profile(
        client, workspace_id,
        {"workspace_id": str(workspace_id), "category": "", "keywords": []},
    )
    return supplied.model_copy(update={"brand_profile": profile})


def _map_rpc_error(exc: APIError) -> HTTPException:
    code = getattr(exc, "code", None)
    if code == "P0002":
        return HTTPException(status.HTTP_404_NOT_FOUND, "Draft or source was not found in this workspace.")
    if code == "42501":
        return HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission to change this draft.")
    if code in {"P0001", "40001"}:
        return HTTPException(status.HTTP_409_CONFLICT, "Draft state or revision changed; reload and retry.")
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Draft operation could not be completed.")


@router.post("", status_code=status.HTTP_201_CREATED, response_model=DraftManagementResponse)
def save_draft(
    payload: SaveDraftRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
) -> DraftManagementResponse:
    """Save version 1 and start compliance review for the persisted content."""
    try:
        content = _decode_content(payload.content, payload.platform)
        review_context = _trusted_review_context(
            workspace_id, None, payload.review_context, payload.opportunity_id
        )
    except (ValueError, ValidationError, TypeError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Draft content or review context is invalid.") from exc
    except (BrandProfileError, RuntimeError, APIError, OSError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Trusted brand or source context could not be loaded.") from exc
    try:
        row = service.create_draft(
            workspace_id=workspace_id, actor_id=UUID(str(current_user["id"])),
            platform=payload.platform, content=content, trend_id=payload.trend_id,
            opportunity_id=payload.opportunity_id, reason=payload.reason,
        )
    except APIError as exc:
        raise _map_rpc_error(exc) from exc
    except (OSError, RuntimeError, TypeError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Draft could not be saved.") from exc
    try:
        _start_review(workspace_id, row, review_context)
        return _response(row)
    except (OSError, RuntimeError, ValueError, TypeError, ValidationError) as exc:
        logger.warning("Draft saved but review setup failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Draft was saved, but compliance review is pending.",
                "draft_id": str(row["id"]), "content_revision": 1}) from None


@router.patch("/{draft_id}", response_model=DraftManagementResponse)
def edit_draft(
    draft_id: UUID, payload: UpdateDraftRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
) -> DraftManagementResponse:
    """Append an edit version and re-run compliance for the new revision."""
    try:
        current = service.get_draft(workspace_id=workspace_id, draft_id=draft_id)
        if current is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found in this workspace.")
        if current.get("status") not in {"draft", "rejected"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "Only draft or rejected drafts can be edited.")
        if payload.content is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "content is required for an edit.")
        content = _decode_content(payload.content, current["platform"]) if payload.content is not None else _decode_content(current["content"], current["platform"])
        review_context = _trusted_review_context(workspace_id, draft_id, payload.review_context)
    except HTTPException:
        raise
    except (OSError, RuntimeError, APIError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Draft could not be loaded.") from exc
    except (ValueError, ValidationError, TypeError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Draft content or review context is invalid.") from exc
    try:
        row = service.update_draft(workspace_id=workspace_id, draft_id=draft_id,
            actor_id=UUID(str(current_user["id"])), content=content, change_type="edit",
            expected_revision=payload.expected_revision, reason=payload.reason)
    except APIError as exc:
        raise _map_rpc_error(exc) from exc
    except (OSError, RuntimeError, TypeError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Draft update could not be persisted.") from exc
    try:
        _start_review(workspace_id, row, review_context)
        return _response(row)
    except (OSError, RuntimeError, ValueError, TypeError, ValidationError) as exc:
        logger.warning("Draft edit saved but review setup failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Draft revision was saved, but compliance review is pending.",
                "draft_id": str(draft_id), "expected_revision": payload.expected_revision}) from None


@router.post("/{draft_id}/review", response_model=DraftManagementResponse)
def retry_draft_review(
    draft_id: UUID, payload: ReviewDraftRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
) -> DraftManagementResponse:
    """Recover review setup for already-persisted current draft content."""
    try:
        row = service.get_draft(workspace_id=workspace_id, draft_id=draft_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found in this workspace.")
        if row.get("status") not in {"draft", "rejected"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "Draft is not awaiting content review.")
        authorization = service.authorize_draft_update(
            workspace_id=workspace_id,
            draft_id=draft_id,
            actor_id=UUID(str(current_user["id"])),
            content=_decode_content(row["content"], row["platform"]),
            change_type="edit",
            expected_revision=row.get("content_revision", 1),
        )
        if authorization.get("authorized") is not True:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission to recover this draft review.")
        request = _trusted_review_context(workspace_id, draft_id, payload.review_context)
        _start_review(workspace_id, row, request)
        return _response(row)
    except HTTPException:
        raise
    except (BrandProfileError, RuntimeError, APIError, OSError, ValueError, TypeError, ValidationError) as exc:
        logger.warning("Draft review recovery failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Current draft review could not be initialized.") from None


@router.post("/{draft_id}/regenerate", response_model=DraftManagementResponse)
async def regenerate_draft(
    draft_id: UUID, payload: UpdateDraftRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
) -> DraftManagementResponse:
    """Regenerate one platform draft using its opportunity context when linked."""
    current = await run_in_threadpool(service.get_draft, workspace_id=workspace_id, draft_id=draft_id)
    if current is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found in this workspace.")
    if current.get("status") not in {"draft", "rejected"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only draft or rejected drafts can be regenerated.")
    try:
        authorization = await run_in_threadpool(
            service.authorize_draft_update,
            workspace_id=workspace_id,
            draft_id=draft_id,
            actor_id=UUID(str(current_user["id"])),
            content=_decode_content(current["content"], current["platform"]),
            change_type="regenerate",
            expected_revision=payload.expected_revision,
        )
    except APIError as exc:
        raise _map_rpc_error(exc) from exc
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
            "Draft regeneration permission could not be verified.") from exc
    if authorization.get("replayed") is True:
        try:
            request = await run_in_threadpool(
                _trusted_review_context, workspace_id, draft_id, payload.review_context
            )
            await run_in_threadpool(_start_review, workspace_id, current, request)
            return _response(current)
        except (BrandProfileError, OSError, RuntimeError, ValueError, TypeError, ValidationError) as exc:
            logger.warning("Persisted regenerated draft review recovery failed", extra={"error_type": type(exc).__name__})
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Persisted revision review is still pending.") from None
    if authorization.get("authorized") is not True:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Draft regeneration authorization was not confirmed.")
    try:
        request = await run_in_threadpool(_trusted_review_context, workspace_id, draft_id, payload.review_context)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (BrandProfileError, RuntimeError, APIError, OSError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
            "Trusted brand or source context could not be loaded; draft was not regenerated.") from exc
    from app.llm.agents.content_generation_agent import generate_content_drafts
    try:
        generated = await generate_content_drafts(request)
        all_drafts = ContentDrafts.model_validate_json(generated["content"])
        content = getattr(all_drafts, current["platform"]).model_dump(mode="json")
    except Exception as exc:  # noqa: BLE001 - the configured provider SDKs have no shared exception base.
        logger.warning("Draft regeneration failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Draft could not be regenerated.") from None
    try:
        row = await run_in_threadpool(service.update_draft, workspace_id=workspace_id, draft_id=draft_id,
            actor_id=UUID(str(current_user["id"])), content=content, change_type="regenerate",
            expected_revision=payload.expected_revision, reason=payload.reason)
        await run_in_threadpool(_start_review, workspace_id, row, request)
        return _response(row)
    except APIError as exc:
        raise _map_rpc_error(exc) from exc
    except (OSError, RuntimeError, ValueError, TypeError, ValidationError) as exc:
        logger.warning("Regenerated draft saved but review setup failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
            "Draft revision was saved, but compliance review is pending; retry with the same expected_revision.") from None


@router.get("/{draft_id}/versions")
def get_draft_versions(
    draft_id: UUID, workspace_id: Annotated[UUID, Depends(require_workspace)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before_version: Annotated[int | None, Query(ge=1)] = None,
) -> dict[str, Any]:
    """List immutable versions newest first using a stable version cursor."""
    if service.get_draft(workspace_id=workspace_id, draft_id=draft_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found in this workspace.")
    versions = service.list_versions(
        workspace_id=workspace_id, draft_id=draft_id, limit=limit, before_version=before_version,
    )
    next_before_version = min((row["version_number"] for row in versions), default=None)
    return {"draft_id": str(draft_id), "workspace_id": str(workspace_id), "limit": limit,
        "before_version": before_version, "next_before_version": next_before_version, "versions": versions}


@router.get("/{draft_id}/compare")
def compare_draft_versions(
    draft_id: UUID, workspace_id: Annotated[UUID, Depends(require_workspace)],
    from_version: Annotated[int, Query(ge=1)], to_version: Annotated[int, Query(ge=1)],
) -> dict[str, Any]:
    """Return two immutable content snapshots from the requested draft."""
    try:
        return service.compare_versions(workspace_id=workspace_id, draft_id=draft_id,
            first=from_version, second=to_version)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft or requested version not found in this workspace.") from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


@router.delete("/{draft_id}", status_code=status.HTTP_200_OK)
def discard_draft(
    draft_id: UUID, workspace_id: Annotated[UUID, Depends(require_workspace)],
    current_user: Annotated[dict, Depends(get_current_user)],
) -> dict[str, Any]:
    """Discard a draft through the existing audited lifecycle transition."""
    from app.db.supabase_client import get_supabase_client
    try:
        return transition_draft_status(get_supabase_client(), workspace_id=workspace_id, draft_id=draft_id,
            to_status="discarded", actor_id=UUID(str(current_user["id"])), comment="Discarded via draft management API")
    except APIError as exc:
        raise _map_rpc_error(exc) from exc
