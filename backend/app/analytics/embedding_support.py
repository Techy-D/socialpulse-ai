"""Shared text preparation and validated embedding generation.

Entity-agnostic so trend embeddings can reuse it later.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence

from app.core.config import settings
from app.nlp.topic_embeddings import (
    EmbeddingBatch,
    EmbeddingConfigurationError,
    EmbeddingProvider,
    EmbeddingResponseError,
    GeminiEmbeddingProvider,
)


class EmbeddingModelMismatchError(EmbeddingResponseError):
    """Raised when the provider reports a different model than requested."""


class EmbeddingDimensionMismatchError(EmbeddingResponseError):
    """Raised when vector dimensions differ from expected or stored ones."""


def configured_embedding_model() -> str:
    model = settings.topic_embedding_model.strip()
    if not model:
        raise EmbeddingConfigurationError("TOPIC_EMBEDDING_MODEL must not be empty.")
    return model


def build_embedding_provider() -> EmbeddingProvider:
    """Build the configured provider from settings (reuses GeminiEmbeddingProvider)."""
    name = settings.topic_embedding_provider.strip().casefold()
    if name != "gemini":
        raise EmbeddingConfigurationError(f"Unsupported embedding provider '{name}'.")

    return GeminiEmbeddingProvider(
        model=configured_embedding_model(),
        api_key=settings.gemini_api_key or None,
        batch_size=settings.topic_embedding_batch_size,
        expected_dimension=settings.topic_embedding_dimensions,
    )


def normalize_text(value: object, *, max_length: int) -> str | None:
    """Collapse whitespace and truncate; return None for missing/blank values."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text[:max_length].rstrip()


def build_labeled_text(fields: Iterable[tuple[str, str | None]]) -> str:
    """Join non-empty fields as 'Label: value' lines."""
    return "\n".join(f"{label}: {value}" for label, value in fields if value)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def to_pgvector(vector: Sequence[float]) -> str:
    """Format a vector as a pgvector text literal, e.g. '[0.1,0.2]'."""
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


async def embed_texts(
    provider: EmbeddingProvider,
    texts: Sequence[str],
    *,
    expected_model: str,
    expected_dimension: int | None = None,
) -> EmbeddingBatch:
    """Embed texts and verify model, count and dimension of the result."""
    if not texts:
        raise ValueError("At least one text is required.")

    batch = await provider.embed(texts)

    if batch.model != expected_model:
        raise EmbeddingModelMismatchError(
            f"expected model '{expected_model}', received '{batch.model}'."
        )

    if len(batch.vectors) != len(texts):
        raise EmbeddingResponseError(
            f"expected {len(texts)} embeddings, received {len(batch.vectors)}."
        )

    dimension = batch.dimension
    if dimension is None:
        raise EmbeddingResponseError("Embedding provider returned no dimension.")

    if expected_dimension is not None and dimension != expected_dimension:
        raise EmbeddingDimensionMismatchError(
            f"expected {expected_dimension} dimensions, received {dimension}."
        )

    if any(len(vector) != dimension for vector in batch.vectors):
        raise EmbeddingDimensionMismatchError("Embedding vector dimensions are inconsistent.")

    return batch
