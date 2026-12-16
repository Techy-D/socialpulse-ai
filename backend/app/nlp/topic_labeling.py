"""Provider-independent semantic labeling for discovered topic clusters."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.llm.gateway import generate
from app.llm.prompts.loader import build_prompt_messages
from app.nlp.topic_models import (
    ClusterStatus,
    ThemeLabel,
    ThemeSource,
    TopicCluster,
    TopicDocument,
)

logger = logging.getLogger(__name__)


class ThemeLabelingError(RuntimeError):
    """Base exception for theme-labeling failures."""


class ThemeLabelingResponseError(ThemeLabelingError):
    """Raised when a labeling response is invalid or inconsistent."""


class GeneratedThemeLabel(BaseModel):
    """Strict intermediate contract for an LLM-generated theme label."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=100)
    description: str = Field(min_length=10, max_length=500)
    confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    keywords: list[str] = Field(default_factory=list, max_length=20)


class ThemeLabeler(Protocol):
    """Interface implemented by theme-labeling providers."""

    async def label(
        self,
        cluster: TopicCluster,
        documents: Sequence[TopicDocument],
    ) -> ThemeLabel:
        """Generate a label for one assigned topic cluster."""
        ...


GenerateFunction = Callable[..., Awaitable[Mapping[str, object]]]


def _normalize_keywords(
    cluster: TopicCluster,
    *,
    limit: int = 10,
) -> list[str]:
    """Return unique, normalized cluster keywords in descending weight order."""

    seen: set[str] = set()
    result: list[str] = []

    for keyword in sorted(
        cluster.keywords,
        key=lambda item: (-item.weight, item.term.casefold()),
    ):
        term = re.sub(r"\s+", " ", keyword.term).strip()
        normalized = term.casefold()

        if not term or normalized in seen:
            continue

        seen.add(normalized)
        result.append(term)

        if len(result) >= limit:
            break

    return result


def _keyword_fallback(cluster: TopicCluster) -> ThemeLabel:
    """Create a deterministic label without an external model."""

    keywords = _normalize_keywords(cluster)

    if keywords:
        name = " & ".join(keywords[:2])
        description = (
            f"Feedback grouped around {', '.join(keywords[:5])}. "
            "This label is based on the cluster's extracted keywords."
        )
        description = description[:500]
        if len(description) < 10:
            description = "A topic identified from the supplied cluster keywords."
    else:
        name = f"Unspecified theme {cluster.topic_id}"
        description = "This cluster has no usable keywords for a more specific label."

    return ThemeLabel(
        name=name[:100],
        description=description,
        source=ThemeSource.KEYWORDS,
        confidence=0.25 if keywords else 0.0,
        keywords=keywords[:20],
    )


def _build_cluster_context(
    cluster: TopicCluster,
    documents: Sequence[TopicDocument],
    *,
    max_documents: int,
    max_characters_per_document: int,
) -> dict[str, object]:
    """Build bounded, evidence-only context for one cluster."""

    document_map = {document.document_id: document for document in documents}
    selected_documents = [
        document_map[document_id]
        for document_id in cluster.document_ids
        if document_id in document_map
    ]

    keywords = _normalize_keywords(cluster)

    examples = [
        {
            "document_id": document.document_id,
            "text": document.text[:max_characters_per_document],
            "platform": document.platform,
        }
        for document in selected_documents[:max_documents]
    ]

    return {
        "topic_id": cluster.topic_id,
        "document_count": cluster.document_count,
        "keywords": keywords,
        "representative_documents": examples,
    }


def _validate_generated_label(
    raw_content: object,
    cluster: TopicCluster,
) -> ThemeLabel:
    """Parse and validate model output against the supplied cluster."""

    if not isinstance(raw_content, str):
        raise ThemeLabelingResponseError("LLM content must be a JSON string.")

    try:
        generated = GeneratedThemeLabel.model_validate_json(raw_content)
    except ValidationError as exc:
        raise ThemeLabelingResponseError(
            "LLM returned a response that does not match the theme-label schema."
        ) from exc

    cluster_keywords = {keyword.casefold() for keyword in _normalize_keywords(cluster)}

    normalized_keywords: list[str] = []
    seen: set[str] = set()

    for keyword in generated.keywords:
        value = keyword.strip()
        normalized = value.casefold()

        if not value or normalized in seen:
            continue

        seen.add(normalized)

        # Generated keywords must be grounded in extracted cluster terms.
        if cluster_keywords and normalized not in cluster_keywords:
            continue

        normalized_keywords.append(value[:100])

    if cluster_keywords and not normalized_keywords:
        normalized_keywords = _normalize_keywords(cluster)[:10]

    return ThemeLabel(
        name=generated.name,
        description=generated.description,
        source=ThemeSource.LLM,
        confidence=generated.confidence,
        keywords=normalized_keywords[:20],
    )


class LLMThemeLabeler:
    """Generate semantic theme labels through the shared LLM gateway."""

    def __init__(
        self,
        *,
        provider: str = "cloud",
        generate_function: GenerateFunction | None = None,
        max_documents: int = 5,
        max_characters_per_document: int = 1_000,
    ) -> None:
        if provider not in {"cloud", "ollama"}:
            raise ValueError("provider must be either 'cloud' or 'ollama'")

        if max_documents < 1:
            raise ValueError("max_documents must be at least 1")

        if max_characters_per_document < 1:
            raise ValueError("max_characters_per_document must be at least 1")

        self.provider = provider
        self.generate_function = generate_function or generate
        self.max_documents = max_documents
        self.max_characters_per_document = max_characters_per_document

    async def label(
        self,
        cluster: TopicCluster,
        documents: Sequence[TopicDocument],
    ) -> ThemeLabel:
        """Generate and validate one theme label."""

        if cluster.status != ClusterStatus.ASSIGNED:
            raise ValueError("Only assigned clusters can receive theme labels.")

        if not cluster.document_ids:
            raise ValueError("Cannot label a cluster without documents.")

        context = _build_cluster_context(
            cluster,
            documents,
            max_documents=self.max_documents,
            max_characters_per_document=self.max_characters_per_document,
        )

        if not context["representative_documents"]:
            raise ValueError("No matching documents were supplied for the cluster.")

        user_request = (
            "Generate a theme label for the supplied topic cluster. "
            "Return only a JSON object matching this JSON schema. "
            "Do not include Markdown fences.\n"
            f"{json.dumps(GeneratedThemeLabel.model_json_schema())}"
        )

        messages = build_prompt_messages(
            "topic_theme_labeling",
            user_request,
            cluster_json=json.dumps(context, ensure_ascii=False),
        )

        result = await self.generate_function(
            messages,
            task="topic_theme_labeling",
            provider=self.provider,
            response_model=GeneratedThemeLabel,
        )

        if not isinstance(result, Mapping):
            raise ThemeLabelingResponseError("LLM gateway returned an invalid response object.")

        return _validate_generated_label(result.get("content"), cluster)


class KeywordThemeLabeler:
    """Deterministic provider-free fallback labeler."""

    async def label(
        self,
        cluster: TopicCluster,
        documents: Sequence[TopicDocument],
    ) -> ThemeLabel:
        """Return a keyword-derived label."""

        del documents

        if cluster.status != ClusterStatus.ASSIGNED:
            raise ValueError("Only assigned clusters can receive theme labels.")

        return _keyword_fallback(cluster)


class ResilientThemeLabeler:
    """Use an LLM labeler with deterministic fallback on provider failures."""

    def __init__(
        self,
        primary: ThemeLabeler,
        fallback: ThemeLabeler | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback or KeywordThemeLabeler()

    async def label(
        self,
        cluster: TopicCluster,
        documents: Sequence[TopicDocument],
    ) -> ThemeLabel:
        """Return an LLM label or a deterministic fallback."""

        try:
            return await self.primary.label(cluster, documents)

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.warning(
                "Theme labeling failed; using keyword fallback",
                extra={"topic_id": cluster.topic_id},
                exc_info=True,
            )

            fallback_label = await self.fallback.label(cluster, documents)

            return fallback_label.model_copy(update={"source": ThemeSource.FALLBACK})


async def label_topic_clusters(
    clusters: Sequence[TopicCluster],
    documents: Sequence[TopicDocument],
    *,
    labeler: ThemeLabeler,
    max_concurrency: int = 3,
) -> dict[int, ThemeLabel]:
    """Label all assigned clusters with bounded concurrency."""

    if max_concurrency < 1:
        raise ValueError("max_concurrency must be at least 1")

    assigned_clusters = [
        cluster for cluster in clusters if cluster.status == ClusterStatus.ASSIGNED
    ]

    topic_ids = [cluster.topic_id for cluster in assigned_clusters]

    if len(topic_ids) != len(set(topic_ids)):
        raise ValueError("Assigned cluster topic IDs must be unique.")

    semaphore = asyncio.Semaphore(max_concurrency)

    async def label_one(cluster: TopicCluster) -> tuple[int, ThemeLabel]:
        async with semaphore:
            return cluster.topic_id, await labeler.label(cluster, documents)

    results = await asyncio.gather(*(label_one(cluster) for cluster in assigned_clusters))

    return dict(results)
