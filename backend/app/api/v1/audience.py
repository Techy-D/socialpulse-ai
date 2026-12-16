"""Workspace-scoped audience theme analysis API."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.core.auth import require_workspace
from app.core.config import settings
from app.db.supabase_client import get_supabase_client
from app.nlp.topic_clustering import BERTopicClusterer
from app.nlp.topic_embeddings import (
    EmbeddingConfigurationError,
    GeminiEmbeddingProvider,
)
from app.nlp.topic_labeling import (
    KeywordThemeLabeler,
    LLMThemeLabeler,
    ResilientThemeLabeler,
)
from app.nlp.topic_models import TopicAnalysisResult, TopicInput
from app.nlp.topic_repository import TopicRepositoryError, load_topic_documents
from app.nlp.topic_service import (
    TopicAnalysisService,
    TopicServiceConfigurationError,
    TopicServiceError,
)

router = APIRouter(tags=["audience"])


class TopicAnalysisRequest(BaseModel):
    """Validated clustering options accepted by the themes endpoint."""

    model_config = ConfigDict(extra="forbid")

    min_cluster_size: int = Field(default=3, ge=2, le=500)
    min_topic_size: int = Field(default=3, ge=2, le=500)
    top_n_words: int = Field(default=10, ge=1, le=50)
    language: str = Field(default="multilingual", min_length=2, max_length=40)


def get_topic_analysis_service() -> TopicAnalysisService:
    """Build the configured provider-independent topic analysis pipeline."""
    if settings.topic_embedding_provider.lower() != "gemini":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The configured topic embedding provider is not supported.",
        )

    if not settings.gemini_api_key.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Topic embedding provider is not configured.",
        )

    try:
        embedding_provider = GeminiEmbeddingProvider(
            model=settings.topic_embedding_model,
            api_key=settings.gemini_api_key,
            batch_size=settings.topic_embedding_batch_size,
            expected_dimension=settings.topic_embedding_dimensions,
        )
    except EmbeddingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Topic embedding provider configuration is invalid.",
        ) from exc

    labeler = ResilientThemeLabeler(
        primary=LLMThemeLabeler(provider="cloud"),
        fallback=KeywordThemeLabeler(),
    )

    return TopicAnalysisService(
        embedding_provider=embedding_provider,
        clusterer=BERTopicClusterer(),
        labeler=labeler,
    )


@router.post(
    "/audience/themes",
    response_model=TopicAnalysisResult,
    summary="Discover audience feedback themes",
)
async def analyze_audience_themes(
    options: TopicAnalysisRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    service: Annotated[TopicAnalysisService, Depends(get_topic_analysis_service)],
) -> TopicAnalysisResult:
    """Analyze feedback belonging to the authenticated workspace."""
    try:
        client = get_supabase_client()
        documents = await run_in_threadpool(
            load_topic_documents,
            client,
            workspace_id,
        )

        topic_input = TopicInput(
            workspace_id=workspace_id,
            documents=documents,
            min_cluster_size=options.min_cluster_size,
            min_topic_size=options.min_topic_size,
            top_n_words=options.top_n_words,
            language=options.language,
        )

        return await service.analyze(topic_input)

    except TopicRepositoryError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Audience feedback could not be loaded.",
        ) from exc
    except TopicServiceConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Topic analysis is not configured correctly.",
        ) from exc
    except TopicServiceError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Audience theme analysis could not be completed.",
        ) from exc
