"""Workspace-scoped opportunity API."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response, status
from postgrest.exceptions import APIError
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.auth import get_current_user, require_workspace
from app.db.supabase_client import get_supabase_client
from app.llm.agents.content_generation_agent import generate_content_drafts
from app.llm.brand_profile_service import BrandProfileError, build_brand_profile
from app.llm.schemas.content_generation import (
    BrandProfileInput,
    ContentDrafts,
    ContentGenerationRequest,
    TrendInsight,
)
from app.nlp.opportunity_service import (
    OpportunityServiceError,
    OpportunityValidationError,
    sync_opportunities,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/opportunities",
    tags=["opportunities"],
)

PAGE_SIZE = 1000

_COLUMNS = (
    "id,workspace_id,product_id,trend_id,status,match_score,match_reason,created_at,updated_at"
)
_PRODUCT_COLUMNS = "id,workspace_id,name,description,category,keywords"
_TREND_COLUMNS = "id,workspace_id,keyword,source,region,trend_value,momentum"
_DRAFT_COLUMNS = "id,workspace_id,trend_id,platform,content,status,content_revision,created_at,updated_at"
_DATABASE_ERRORS = (RuntimeError, APIError, httpx.HTTPError)

# A generation claim older than this may be taken over by another request.
_GENERATION_CLAIM_TIMEOUT_SECONDS = 600

# Postgres error codes raised by the draft-generation functions.
_PG_NOT_FOUND = "P0002"
_PG_WRONG_STATE = "55000"
_PG_CLAIM_MISSING = "55006"

_PLATFORM_ORDER = {"instagram": 0, "youtube": 1, "linkedin": 2}

OpportunityStatus = Literal["pending", "accepted", "rejected"]


class OpportunityResponse(BaseModel):
    id: UUID
    product_id: UUID
    trend_id: UUID
    status: OpportunityStatus
    match_score: float | None = None  # 0-1
    match_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class OpportunityListResponse(BaseModel):
    workspace_id: UUID
    total: int
    opportunities: list[OpportunityResponse]


class OpportunityDraftResponse(BaseModel):
    id: UUID
    trend_id: UUID | None = None
    platform: str
    status: str
    content_revision: int = 1
    content: dict[str, Any] | str  # Parsed JSON when the content is a JSON object.
    created_at: datetime
    updated_at: datetime


class GenerateDraftsResponse(BaseModel):
    workspace_id: UUID
    opportunity_id: UUID
    generated: bool  # False when existing linked drafts were returned.
    draft_ids: list[UUID]
    drafts: list[OpportunityDraftResponse]


def _database_unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


def _log_degraded(step: str, exc: Exception, workspace_id: UUID) -> None:
    # Log only the type: messages can carry request details.
    logger.warning("%s failed (%s) for workspace %s", step, type(exc).__name__, workspace_id)


def _to_opportunity(row: Any, workspace_id: UUID) -> OpportunityResponse | None:
    """Validate a row; rows of another workspace or bad shape are dropped."""
    if not isinstance(row, dict) or str(row.get("workspace_id")) != str(workspace_id):
        return None
    try:
        return OpportunityResponse.model_validate(row)
    except ValidationError:
        return None


def _load_opportunities(workspace_id: UUID) -> list[OpportunityResponse]:
    """Load the workspace's non-rejected opportunities, newest first."""
    client = get_supabase_client()
    items: list[OpportunityResponse] = []
    start = 0

    while True:
        page = (
            client.table("opportunities")
            .select(_COLUMNS)
            .eq("workspace_id", str(workspace_id))
            .neq("status", "rejected")
            .order("created_at", desc=True)
            .order("id")
            .range(start, start + PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        skipped = 0
        for row in page:
            item = _to_opportunity(row, workspace_id)
            if item is None:
                skipped += 1
            else:
                items.append(item)

        if skipped:
            logger.warning(
                "Ignored invalid opportunity rows",
                extra={"workspace_id": str(workspace_id), "skipped": skipped},
            )

        if len(page) < PAGE_SIZE:
            return items

        start += PAGE_SIZE


def _decide_opportunity(
    workspace_id: UUID, opportunity_id: UUID, new_status: OpportunityStatus
) -> OpportunityResponse:
    """Move a pending opportunity to ``new_status``.

    The update is a single conditional statement (``status = 'pending'``), so
    concurrent decisions cannot overwrite each other: only one matches.
    """
    client = get_supabase_client()

    updated = (
        client.table("opportunities")
        .update({"status": new_status, "updated_at": datetime.now(UTC).isoformat()})
        .eq("id", str(opportunity_id))
        .eq("workspace_id", str(workspace_id))
        .eq("status", "pending")
        .execute()
        .data
    ) or []

    if updated:
        item = _to_opportunity(updated[0], workspace_id)
        if item is None:
            raise RuntimeError("Unexpected opportunity row.")
        return item

    # Nothing matched: tell "does not exist here" from "already decided".
    existing = (
        client.table("opportunities")
        .select("id,workspace_id,status")
        .eq("id", str(opportunity_id))
        .eq("workspace_id", str(workspace_id))
        .limit(1)
        .execute()
        .data
    ) or []

    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Opportunity not found.")

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Opportunity has already been decided.",
    )


async def _decide(
    workspace_id: UUID, opportunity_id: UUID, new_status: OpportunityStatus
) -> OpportunityResponse:
    try:
        return await run_in_threadpool(
            _decide_opportunity, workspace_id, opportunity_id, new_status
        )
    except _DATABASE_ERRORS as exc:
        _log_degraded("Opportunity decision", exc, workspace_id)
        raise _database_unavailable("Opportunity could not be updated.") from exc


# --- Draft generation ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _GenerationContext:
    opportunity: dict[str, Any]
    product: dict[str, Any]
    trend: dict[str, Any]
    brand_profile: BrandProfileInput


def _to_draft(row: Any, workspace_id: UUID) -> OpportunityDraftResponse | None:
    if not isinstance(row, dict) or str(row.get("workspace_id")) != str(workspace_id):
        return None

    content = row.get("content")
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            content = parsed

    try:
        return OpportunityDraftResponse.model_validate({**row, "content": content})
    except ValidationError:
        return None


def _sorted(drafts: list[OpportunityDraftResponse]) -> list[OpportunityDraftResponse]:
    return sorted(drafts, key=lambda d: (_PLATFORM_ORDER.get(d.platform, 99), d.created_at))


def _load_linked_drafts(
    client: Any, workspace_id: UUID, opportunity_id: UUID
) -> list[OpportunityDraftResponse]:
    links = (
        client.table("opportunity_drafts")
        .select("draft_id")
        .eq("workspace_id", str(workspace_id))
        .eq("opportunity_id", str(opportunity_id))
        .execute()
        .data
    ) or []
    draft_ids = [str(r["draft_id"]) for r in links if isinstance(r, dict) and r.get("draft_id")]
    if not draft_ids:
        return []

    rows = (
        client.table("drafts")
        .select(_DRAFT_COLUMNS)
        .eq("workspace_id", str(workspace_id))
        .in_("id", draft_ids)
        .execute()
        .data
    ) or []

    drafts = [d for d in (_to_draft(row, workspace_id) for row in rows) if d is not None]
    if len(drafts) != len(rows):
        raise RuntimeError("Unexpected draft rows.")
    return _sorted(drafts)


def _linked_drafts(workspace_id: UUID, opportunity_id: UUID) -> list[OpportunityDraftResponse]:
    return _load_linked_drafts(get_supabase_client(), workspace_id, opportunity_id)


def _load_one(
    client: Any, table: str, columns: str, workspace_id: UUID, row_id: Any
) -> dict | None:
    rows = (
        client.table(table)
        .select(columns)
        .eq("id", str(row_id))
        .eq("workspace_id", str(workspace_id))
        .limit(1)
        .execute()
        .data
    ) or []
    row = rows[0] if rows else None
    if not isinstance(row, dict) or str(row.get("workspace_id")) != str(workspace_id):
        return None
    return row


def _load_generation_context(
    workspace_id: UUID,
    opportunity_id: UUID,
    *,
    include_context_for_existing: bool = False,
) -> tuple[list[OpportunityDraftResponse], _GenerationContext | None]:
    """Return linked drafts if any exist, otherwise what generation needs."""
    client = get_supabase_client()

    opportunity = _load_one(client, "opportunities", _COLUMNS, workspace_id, opportunity_id)
    if opportunity is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Opportunity not found.")

    if opportunity.get("status") != "accepted":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Opportunity must be accepted before drafts can be generated.",
        )

    linked = _load_linked_drafts(client, workspace_id, opportunity_id)
    if linked and not include_context_for_existing:
        return linked, None

    product = _load_one(
        client, "products", _PRODUCT_COLUMNS, workspace_id, opportunity["product_id"]
    )
    trend = _load_one(client, "trends", _TREND_COLUMNS, workspace_id, opportunity["trend_id"])
    if product is None or trend is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Opportunity product or trend not found.",
        )

    brand_profile = build_brand_profile(client, workspace_id, product)
    return linked, _GenerationContext(opportunity, product, trend, brand_profile)


def _build_generation_request(context: _GenerationContext) -> ContentGenerationRequest:
    product, trend, opportunity = context.product, context.trend, context.opportunity
    keyword = trend["keyword"].strip()
    name = product["name"].strip()

    lines = [
        f"Create content that connects the trend '{keyword}' with the product '{name}'.",
        "Only make claims supported by the product details given here.",
    ]
    if isinstance(product.get("description"), str) and product["description"].strip():
        lines.append(f"Product description: {product['description'].strip()}")
    if isinstance(opportunity.get("match_reason"), str) and opportunity["match_reason"].strip():
        lines.append(f"Why this trend fits the product: {opportunity['match_reason'].strip()}")

    return ContentGenerationRequest(
        brand_profile=context.brand_profile,
        topic=f"{keyword} - {name}",
        user_request="\n".join(lines),
        trend_insights=[
            TrendInsight(
                keyword=keyword,
                source=trend.get("source") or "",
                region=trend.get("region") or "",
                trend_value=trend.get("trend_value"),
                momentum=trend.get("momentum") or "",
            )
        ],
    )


def _http_error_for_rpc(exc: APIError, workspace_id: UUID, step: str, detail: str) -> HTTPException:
    """Map the draft-generation functions' error codes to HTTP responses."""
    code = getattr(exc, "code", None)
    if code == _PG_NOT_FOUND:
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Opportunity not found.")
    if code == _PG_WRONG_STATE:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Opportunity must be accepted before drafts can be generated.",
        )
    if code == _PG_CLAIM_MISSING:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Draft generation for this opportunity is no longer active. Please retry.",
        )
    _log_degraded(step, exc, workspace_id)
    return _database_unavailable(detail)


def _claim_generation(workspace_id: UUID, opportunity_id: UUID) -> UUID | None:
    """Claim generation with a fresh token.

    Returns the token when the claim succeeds, or None when drafts already
    exist or another request holds a live claim.
    """
    claim_token = uuid4()
    data = (
        get_supabase_client()
        .rpc(
            "claim_opportunity_draft_generation",
            {
                "p_workspace_id": str(workspace_id),
                "p_opportunity_id": str(opportunity_id),
                "p_claim_token": str(claim_token),
                "p_stale_after_seconds": _GENERATION_CLAIM_TIMEOUT_SECONDS,
            },
        )
        .execute()
        .data
    )
    if not isinstance(data, bool):
        raise TypeError("Unexpected generation claim response.")
    return claim_token if data else None


def _release_generation(workspace_id: UUID, opportunity_id: UUID, claim_token: UUID) -> None:
    get_supabase_client().rpc(
        "release_opportunity_draft_generation",
        {
            "p_workspace_id": str(workspace_id),
            "p_opportunity_id": str(opportunity_id),
            "p_claim_token": str(claim_token),
        },
    ).execute()


async def _release_claim(workspace_id: UUID, opportunity_id: UUID, claim_token: UUID) -> None:
    """Best-effort release of this request's own claim; never masks the failure.

    The database ignores a token that is no longer current. If the release
    fails, the claim becomes retryable once it goes stale.
    """
    try:
        await run_in_threadpool(_release_generation, workspace_id, opportunity_id, claim_token)
    except _DATABASE_ERRORS as exc:
        _log_degraded("Draft generation claim release", exc, workspace_id)


def _persist_drafts(
    workspace_id: UUID,
    opportunity_id: UUID,
    claim_token: UUID,
    created_by: str,
    drafts: ContentDrafts,
) -> tuple[bool, list[OpportunityDraftResponse]]:
    """Save drafts and links atomically; returns (created, drafts)."""
    payload = [
        {"platform": platform, "content": json.dumps(draft.model_dump(), ensure_ascii=False)}
        for platform, draft in (
            ("instagram", drafts.instagram),
            ("youtube", drafts.youtube),
            ("linkedin", drafts.linkedin),
        )
    ]

    data = (
        get_supabase_client()
        .rpc(
            "persist_opportunity_drafts",
            {
                "p_workspace_id": str(workspace_id),
                "p_opportunity_id": str(opportunity_id),
                "p_claim_token": str(claim_token),
                "p_created_by": created_by,
                "p_drafts": payload,
            },
        )
        .execute()
        .data
    )

    if not isinstance(data, dict) or not isinstance(data.get("drafts"), list):
        raise TypeError("Unexpected draft persistence response.")

    saved = [d for d in (_to_draft(row, workspace_id) for row in data["drafts"]) if d is not None]
    if len(saved) != len(data["drafts"]):
        raise RuntimeError("Unexpected draft rows.")

    return bool(data.get("created")), _sorted(saved)


def _drafts_response(
    workspace_id: UUID,
    opportunity_id: UUID,
    drafts: list[OpportunityDraftResponse],
    *,
    generated: bool,
) -> GenerateDraftsResponse:
    return GenerateDraftsResponse(
        workspace_id=workspace_id,
        opportunity_id=opportunity_id,
        generated=generated,
        draft_ids=[d.id for d in drafts],
        drafts=drafts,
    )


async def _initialize_draft_review_checkpoints(
    workspace_id: UUID,
    request: ContentGenerationRequest,
    drafts: list[OpportunityDraftResponse],
) -> None:
    """Create or recover one review checkpoint for each persisted platform draft."""
    from app.agents.content_graph import start_content_graph
    from app.analytics.embedding_support import build_embedding_provider

    current_ids = {str(row.id) for row in drafts}
    comparison_by_platform: dict[str, list[dict[str, Any]]] = {}
    client = get_supabase_client()
    for platform in {row.platform for row in drafts}:
        upper_rows = (client.table("drafts").select("id")
            .eq("workspace_id", str(workspace_id)).eq("platform", platform)
            .order("id", desc=True).limit(1).execute().data) or []
        if not upper_rows:
            comparison_by_platform[platform] = []
            continue
        upper_id = str(upper_rows[0]["id"])
        # UUID ordering gives stable keyset progress and bounds IDs above the
        # captured maximum, but UUIDs are not creation-ordered: a later insert
        # whose UUID sorts below upper_id may still enter this comparison run.
        cursor: str | None = None
        seen: set[str] = set()
        rows_for_platform: list[dict[str, Any]] = []
        while True:
            query = (client.table("drafts").select(_DRAFT_COLUMNS)
                .eq("workspace_id", str(workspace_id)).eq("platform", platform)
                .lte("id", upper_id).order("id").limit(PAGE_SIZE))
            if cursor is not None:
                query = query.gt("id", cursor)
            page = query.execute().data or []
            if not page:
                break
            last_id = str(page[-1].get("id", "")) if isinstance(page[-1], dict) else ""
            if not last_id or last_id <= (cursor or "") or last_id in seen:
                raise RuntimeError("Draft comparison cursor did not advance.")
            for row in page:
                if not isinstance(row, dict) or not row.get("id"):
                    raise RuntimeError("Invalid persisted draft in comparison inventory.")
                row_id = str(row["id"])
                if row_id not in seen:
                    seen.add(row_id)
                    if row_id not in current_ids:
                        rows_for_platform.append(row)
            cursor = last_id
        comparison_by_platform[platform] = rows_for_platform
    embedding_provider = None
    if any(comparison_by_platform.values()):
        try:
            embedding_provider = build_embedding_provider()
        except (RuntimeError, ValueError, TypeError):
            # The checker will preserve a review-required finding when references
            # exist but no configured provider can be constructed.
            embedding_provider = None

    for draft in drafts:
        if draft.status not in {"draft", "awaiting_approval"}:
            continue
        if draft.platform not in {"instagram", "youtube", "linkedin"}:
            raise ValueError("Persisted draft has an unsupported platform.")
        if not isinstance(draft.content, dict):
            raise TypeError("Persisted draft content is not a JSON object.")
        await start_content_graph(
            workspace_id=workspace_id,
            draft_id=draft.id,
            request=request,
            platform=draft.platform,
            seed_drafts={draft.platform: draft.content},
            comparison_drafts=comparison_by_platform[draft.platform],
            embedding_provider=embedding_provider,
            content_revision=draft.content_revision,
        )


# --- Routes ----------------------------------------------------------------


@router.get(
    "",
    response_model=OpportunityListResponse,
    summary="List the workspace's open opportunities",
)
async def list_opportunities(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
) -> OpportunityListResponse:
    """Synchronize matches into opportunities, then list all but rejected ones."""
    try:
        await run_in_threadpool(sync_opportunities, get_supabase_client(), workspace_id)
    except OpportunityValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid opportunity request.",
        ) from exc
    except (OpportunityServiceError, *_DATABASE_ERRORS) as exc:
        _log_degraded("Opportunity synchronization", exc, workspace_id)
        raise _database_unavailable("Opportunities could not be synchronized.") from exc

    try:
        items = await run_in_threadpool(_load_opportunities, workspace_id)
    except _DATABASE_ERRORS as exc:
        _log_degraded("Opportunity listing", exc, workspace_id)
        raise _database_unavailable("Opportunities could not be loaded.") from exc

    return OpportunityListResponse(workspace_id=workspace_id, total=len(items), opportunities=items)


@router.post(
    "/{opportunity_id}/accept",
    response_model=OpportunityResponse,
    summary="Accept a pending opportunity",
)
async def accept_opportunity(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    opportunity_id: UUID,
) -> OpportunityResponse:
    return await _decide(workspace_id, opportunity_id, "accepted")


@router.post(
    "/{opportunity_id}/reject",
    response_model=OpportunityResponse,
    summary="Reject a pending opportunity",
)
async def reject_opportunity(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    opportunity_id: UUID,
) -> OpportunityResponse:
    return await _decide(workspace_id, opportunity_id, "rejected")


@router.post(
    "/{opportunity_id}/generate-drafts",
    response_model=GenerateDraftsResponse,
    summary="Generate platform drafts for an accepted opportunity",
)
async def generate_opportunity_drafts(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    opportunity_id: UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    response: Response,
) -> GenerateDraftsResponse:
    """Create Instagram, YouTube and LinkedIn drafts once per opportunity.

    Generation is claimed in the database before the LLM is called, so
    concurrent requests cannot both generate. Already linked drafts are
    returned without calling the LLM (200); newly generated drafts return 201;
    a request that loses the claim with no drafts yet gets 409.
    """
    try:
        existing, context = await run_in_threadpool(
            _load_generation_context, workspace_id, opportunity_id
        )
    except BrandProfileError as exc:
        _log_degraded("Brand profile preparation", exc, workspace_id)
        raise _database_unavailable("Brand profile could not be prepared.") from exc
    except _DATABASE_ERRORS as exc:
        _log_degraded("Opportunity draft context load", exc, workspace_id)
        raise _database_unavailable("Opportunity data could not be loaded.") from exc

    if context is None:
        try:
            _, context = await run_in_threadpool(
                _load_generation_context,
                workspace_id,
                opportunity_id,
                include_context_for_existing=True,
            )
        except BrandProfileError as exc:
            _log_degraded("Brand profile preparation", exc, workspace_id)
            raise _database_unavailable(
                "Existing drafts are saved, but review setup could not be prepared. Retry this request."
            ) from exc
        except _DATABASE_ERRORS as exc:
            _log_degraded("Draft review context load", exc, workspace_id)
            raise _database_unavailable(
                "Existing drafts are saved, but review setup could not be prepared. Retry this request."
            ) from exc
        try:
            await _initialize_draft_review_checkpoints(
                workspace_id, _build_generation_request(context), existing
            )
        except Exception as exc:
            _log_degraded("Draft review checkpoint recovery", exc, workspace_id)
            raise _database_unavailable(
                "Drafts are saved, but review checkpoints are not ready. Retry this request."
            ) from exc
        return _drafts_response(workspace_id, opportunity_id, existing, generated=False)

    try:
        claim_token = await run_in_threadpool(_claim_generation, workspace_id, opportunity_id)
    except APIError as exc:
        raise _http_error_for_rpc(
            exc, workspace_id, "Draft generation claim", "Draft generation could not be started."
        ) from exc
    except _DATABASE_ERRORS as exc:
        _log_degraded("Draft generation claim", exc, workspace_id)
        raise _database_unavailable("Draft generation could not be started.") from exc

    if claim_token is None:
        # Either another request finished meanwhile, or one is still generating.
        try:
            linked = await run_in_threadpool(_linked_drafts, workspace_id, opportunity_id)
        except _DATABASE_ERRORS as exc:
            _log_degraded("Opportunity draft lookup", exc, workspace_id)
            raise _database_unavailable("Opportunity data could not be loaded.") from exc

        if linked:
            try:
                _, linked_context = await run_in_threadpool(
                    _load_generation_context,
                    workspace_id,
                    opportunity_id,
                    include_context_for_existing=True,
                )
                await _initialize_draft_review_checkpoints(
                    workspace_id,
                    _build_generation_request(linked_context),
                    linked,
                )
            except Exception as exc:
                _log_degraded("Draft review checkpoint recovery", exc, workspace_id)
                raise _database_unavailable(
                    "Drafts are saved, but review checkpoints are not ready. Retry this request."
                ) from exc
            return _drafts_response(workspace_id, opportunity_id, linked, generated=False)

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Draft generation is already in progress for this opportunity.",
        )

    completed = False
    try:
        try:
            generated = ContentDrafts.model_validate(
                await generate_content_drafts(_build_generation_request(context))
            )
        except Exception as exc:  # Gateway/provider failures have no common base class.
            _log_degraded("Draft generation", exc, workspace_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Drafts could not be generated.",
            ) from exc

        try:
            created, drafts = await run_in_threadpool(
                _persist_drafts,
                workspace_id,
                opportunity_id,
                claim_token,
                str(current_user["id"]),
                generated,
            )
        except APIError as exc:
            raise _http_error_for_rpc(
                exc, workspace_id, "Draft persistence", "Drafts could not be saved."
            ) from exc
        except _DATABASE_ERRORS as exc:
            _log_degraded("Draft persistence", exc, workspace_id)
            raise _database_unavailable("Drafts could not be saved.") from exc

        try:
            await _initialize_draft_review_checkpoints(
                workspace_id, _build_generation_request(context), drafts
            )
        except Exception as exc:
            _log_degraded("Draft review checkpoint creation", exc, workspace_id)
            raise _database_unavailable(
                "Drafts are saved, but review checkpoints are not ready. Retry this request."
            ) from exc

        completed = True
    finally:
        # Any failure (including client cancellation) returns the opportunity
        # to a retryable state instead of leaving it marked as generating.
        if not completed:
            await asyncio.shield(_release_claim(workspace_id, opportunity_id, claim_token))

    if created:
        response.status_code = status.HTTP_201_CREATED
    return _drafts_response(workspace_id, opportunity_id, drafts, generated=created)
