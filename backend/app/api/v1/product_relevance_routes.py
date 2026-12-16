"""Workspace-scoped product relevance scoring API."""

import logging
from dataclasses import replace
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from app.analytics.brand_safety import BrandSafetyResult, evaluate_brand_safety_batch
from app.analytics.brand_safety_settings import load_brand_safety_rules
from app.analytics.embedding_support import (
    EmbeddingDimensionMismatchError,
    build_embedding_provider,
    configured_embedding_model,
    content_hash,
    embed_texts,
)
from app.analytics.product_embedding_ingestion import (
    ProductEmbeddingIngestionError,
    ProductEmbeddingIngestor,
)
from app.analytics.product_embedding_store import (
    ProductEmbeddingStore,
    ProductEmbeddingStoreError,
)
from app.analytics.product_profile import ProductProfile, prepare_product_text
from app.analytics.product_relevance import (
    EmbeddingRef,
    ProductRelevanceScorer,
    TrendCandidate,
    TrendRelevanceResult,
)
from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.nlp.topic_embeddings import EmbeddingConfigurationError, EmbeddingError
from app.nlp.topic_models import TopicAnalysisResult, TopicInput, TopicStatus
from app.nlp.topic_repository import TopicRepositoryError, load_topic_documents
from app.nlp.topic_service import TopicServiceConfigurationError, TopicServiceError

from .audience import TopicAnalysisRequest, get_topic_analysis_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/products",
    tags=["product-relevance"],
)

TRENDS_PAGE_SIZE = 1000

_DATABASE_ERRORS = (RuntimeError, APIError, httpx.HTTPError)
_EMBEDDING_ERRORS = (EmbeddingConfigurationError, EmbeddingError, EmbeddingDimensionMismatchError)


class RelevanceRequest(BaseModel):
    """Operational options only; brand-safety rules are loaded server-side."""

    model_config = ConfigDict(extra="forbid")

    include_theme_analysis: bool = True


class RelevanceMatch(BaseModel):
    trend_id: str
    keyword: str
    rank: int
    match_score: float  # 0-1
    match_reason: str
    weight_coverage: float  # Percent of scoring weight backed by evidence.
    missing_factors: list[str]


class ExcludedTrend(BaseModel):
    trend_id: str
    keyword: str
    rule_type: str
    rule_value: str
    reason: str


class UnscoredTrend(BaseModel):
    trend_id: str
    keyword: str
    reason: str


class RelevanceResponse(BaseModel):
    workspace_id: UUID
    product_id: UUID
    embedding_status: Literal["ok", "unavailable", "not_needed"]
    theme_analysis_status: Literal["ok", "unavailable", "skipped"]
    persisted_count: int
    matches: list[RelevanceMatch]
    excluded_trends: list[ExcludedTrend]
    unscored_trends: list[UnscoredTrend]


def _database_unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


def _log_degraded(step: str, exc: Exception, workspace_id: UUID) -> None:
    # Log only the type: messages can carry provider details.
    logger.warning("%s failed (%s) for workspace %s", step, type(exc).__name__, workspace_id)


def _load_trends(workspace_id: UUID) -> list[dict[str, Any]]:
    """Load successfully collected trend rows, newest first."""
    client = get_supabase_client()
    rows: list[dict[str, Any]] = []
    start = 0

    while True:
        page = (
            client.table("trends")
            .select("id,workspace_id,keyword,region,checked_at")
            .eq("workspace_id", str(workspace_id))
            .eq("source_status", "checked")
            .order("checked_at", desc=True)
            .order("id")
            .range(start, start + TRENDS_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        rows.extend(
            row
            for row in page
            if isinstance(row, dict)
            and row.get("id")
            and str(row.get("workspace_id")) == str(workspace_id)
            and isinstance(row.get("keyword"), str)
            and row["keyword"].strip()
        )

        if len(page) < TRENDS_PAGE_SIZE:
            return rows

        start += TRENDS_PAGE_SIZE


def _latest_per_keyword(rows: list[dict[str, Any]], workspace_id: UUID) -> list[TrendCandidate]:
    """One candidate per keyword and region; rows must be newest first."""
    latest: dict[tuple[str, str], TrendCandidate] = {}
    for row in rows:
        key = (
            " ".join(row["keyword"].split()).casefold(),
            str(row.get("region") or "").casefold(),
        )
        if key not in latest:
            latest[key] = TrendCandidate(
                trend_id=str(row["id"]),
                workspace_id=str(workspace_id),
                keyword=row["keyword"],
            )
    return list(latest.values())


async def _product_embedding(
    store: ProductEmbeddingStore, profile: ProductProfile
) -> EmbeddingRef | None:
    """Refresh and load the product embedding; None when no current one exists."""
    workspace_id = UUID(profile.workspace_id)
    ingestion_errors = (
        ProductEmbeddingIngestionError,
        ProductEmbeddingStoreError,
        *_EMBEDDING_ERRORS,
    )

    try:
        await ProductEmbeddingIngestor(store=store).ingest_product(
            profile.workspace_id, profile.product_id
        )
    except ingestion_errors as exc:
        _log_degraded("Product embedding ingestion", exc, workspace_id)

    try:
        model = configured_embedding_model().strip()
    except _EMBEDDING_ERRORS as exc:
        _log_degraded("Embedding configuration", exc, workspace_id)
        return None

    try:
        stored = await store.fetch_embedding(profile.workspace_id, profile.product_id, model)
    except ProductEmbeddingStoreError as exc:
        _log_degraded("Product embedding load", exc, workspace_id)
        return None

    # A vector built from an older version of the product is not evidence.
    if stored is None or stored[0] != content_hash(prepare_product_text(profile)):
        return None

    try:
        return EmbeddingRef(model=model, vector=stored[1])
    except ValueError as exc:  # Unusable stored vector.
        _log_degraded("Product embedding load", exc, workspace_id)
        return None


async def _embed_trends(
    candidates: list[TrendCandidate], product_embedding: EmbeddingRef, workspace_id: UUID
) -> list[TrendCandidate]:
    """Embed trend keywords with the product's model; unchanged on failure."""
    texts = list(dict.fromkeys(" ".join(c.keyword.split()) for c in candidates))

    try:
        batch = await embed_texts(
            build_embedding_provider(),
            texts,
            expected_model=product_embedding.model,
            expected_dimension=len(product_embedding.vector),
        )
    except _EMBEDDING_ERRORS as exc:
        _log_degraded("Trend embedding", exc, workspace_id)
        return candidates

    try:
        refs = {text: EmbeddingRef.from_batch(batch, i) for i, text in enumerate(texts)}
    except ValueError as exc:  # Unusable returned vector.
        _log_degraded("Trend embedding", exc, workspace_id)
        return candidates

    return [replace(c, embedding=refs[" ".join(c.keyword.split())]) for c in candidates]


async def _theme_analysis(workspace_id: UUID) -> TopicAnalysisResult | None:
    """Run the existing audience theme pipeline; None when unavailable."""
    try:
        service = get_topic_analysis_service()
        documents = await run_in_threadpool(
            load_topic_documents, get_supabase_client(), workspace_id
        )
        if not documents:
            return None

        options = TopicAnalysisRequest()
        return await service.analyze(
            TopicInput(
                workspace_id=workspace_id,
                documents=documents,
                **options.model_dump(),
            )
        )
    except (
        HTTPException,  # Raised by the service factory when not configured.
        TopicRepositoryError,
        TopicServiceConfigurationError,
        TopicServiceError,
        # Failures the service or repository may pass through unwrapped.
        *_EMBEDDING_ERRORS,
        APIError,
        httpx.HTTPError,
    ) as exc:
        _log_degraded("Theme analysis", exc, workspace_id)
        return None


def _persist_matches(workspace_id: UUID, product_id: UUID, matches: list[RelevanceMatch]) -> None:
    """Make the product's stored matches equal ``matches`` in one transaction."""
    get_supabase_client().rpc(
        "replace_trend_product_matches",
        {
            "p_workspace_id": str(workspace_id),
            "p_product_id": str(product_id),
            "p_matches": [
                {
                    "trend_id": match.trend_id,
                    "match_score": match.match_score,
                    "match_reason": match.match_reason,
                }
                for match in matches
            ],
        },
    ).execute()


def _to_match(result: TrendRelevanceResult) -> RelevanceMatch:
    return RelevanceMatch(
        trend_id=result.trend_id,
        keyword=result.keyword,
        rank=result.rank,
        match_score=round(result.score / 100.0, 4),
        match_reason=result.explanation,
        weight_coverage=result.weight_coverage,
        missing_factors=[factor.value for factor in result.missing_factors],
    )


def _to_excluded(result: BrandSafetyResult, keyword: str) -> ExcludedTrend:
    return ExcludedTrend(
        trend_id=result.trend_id,
        keyword=keyword,
        rule_type=result.rule_type.value,
        rule_value=result.rule_value,
        reason=result.reason,
    )


@router.post(
    "/{product_id}/relevance",
    response_model=RelevanceResponse,
    summary="Score and rank trends for a product",
)
async def score_product_relevance(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    product_id: UUID,
    options: RelevanceRequest,
) -> RelevanceResponse:
    """Apply brand safety, score eligible trends and persist the matches."""
    store = ProductEmbeddingStore()

    try:
        product_rows = await store.fetch_products(str(workspace_id), [str(product_id)])
    except ProductEmbeddingStoreError as exc:
        raise _database_unavailable("Product could not be loaded.") from exc

    if not product_rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")

    profile = ProductProfile.from_row(product_rows[0], workspace_id=str(workspace_id))
    if profile is None:
        raise HTTPException(
            status_code=422,
            detail="Product needs a name, description or keywords to be scored.",
        )

    # Loaded before any scoring work; a failure here never means "no rules".
    try:
        rules = await run_in_threadpool(
            load_brand_safety_rules, get_supabase_client(), workspace_id
        )
    except (*_DATABASE_ERRORS, ValueError) as exc:
        _log_degraded("Brand-safety settings load", exc, workspace_id)
        raise _database_unavailable("Brand-safety settings could not be loaded.") from exc

    try:
        trend_rows = await run_in_threadpool(_load_trends, workspace_id)
    except _DATABASE_ERRORS as exc:
        raise _database_unavailable("Trend data could not be loaded.") from exc

    # Brand safety is a gate and runs before any scoring work.
    all_candidates = [
        TrendCandidate(
            trend_id=str(row["id"]),
            workspace_id=str(workspace_id),
            keyword=row["keyword"],
        )
        for row in trend_rows
    ]
    excluded_ids = {
        result.trend_id
        for result in evaluate_brand_safety_batch(all_candidates, rules)
        if result.is_excluded
    }

    latest = _latest_per_keyword(trend_rows, workspace_id)
    excluded = [
        _to_excluded(result, candidate.keyword.strip())
        for candidate, result in zip(latest, evaluate_brand_safety_batch(latest, rules))
        if result.is_excluded
    ]
    eligible = [c for c in latest if c.trend_id not in excluded_ids]

    embedding_status = "not_needed"
    theme_status = "skipped"
    results: tuple[TrendRelevanceResult, ...] = ()

    if eligible:
        product_embedding = await _product_embedding(store, profile)
        embedding_status = "unavailable"
        if product_embedding is not None:
            eligible = await _embed_trends(eligible, product_embedding, workspace_id)
            if all(c.embedding is not None for c in eligible):
                embedding_status = "ok"

        if options.include_theme_analysis:
            themes = await _theme_analysis(workspace_id)
            theme_status = "unavailable"
            if themes is not None:
                if themes.status in (TopicStatus.OK, TopicStatus.PARTIAL):
                    theme_status = "ok"
                eligible = [replace(c, theme_analysis=themes) for c in eligible]

        # The trends table holds no category, related terms, classification or
        # sentiment, so those stay unset.
        results = ProductRelevanceScorer().rank_trends(
            profile, eligible, product_embedding=product_embedding
        )

    matches = [_to_match(r) for r in results if r.score is not None]
    unscored = [
        UnscoredTrend(trend_id=r.trend_id, keyword=r.keyword, reason=r.explanation)
        for r in results
        if r.score is None
    ]

    try:
        await run_in_threadpool(_persist_matches, workspace_id, product_id, matches)
    except _DATABASE_ERRORS as exc:
        raise _database_unavailable("Relevance matches could not be saved.") from exc

    return RelevanceResponse(
        workspace_id=workspace_id,
        product_id=product_id,
        embedding_status=embedding_status,
        theme_analysis_status=theme_status,
        persisted_count=len(matches),
        matches=matches,
        excluded_trends=excluded,
        unscored_trends=unscored,
    )
