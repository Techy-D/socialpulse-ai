"""Provider-independent embedding contracts and Gemini embedding adapter.

Features:
- Stable embedding provider protocol.
- Immutable and validated embedding batch results.
- Strict response ordering and vector validation.
- Configurable asynchronous batching.
- Gemini embeddings through LiteLLM.
- Dependency injection for deterministic tests.

No model downloads or network calls occur at import time.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol


class EmbeddingError(RuntimeError):
    """Base exception for embedding operations."""


class EmbeddingConfigurationError(EmbeddingError):
    """Raised when embedding configuration is invalid."""


class EmbeddingResponseError(EmbeddingError):
    """Raised when an embedding provider returns invalid data."""


EmbeddingVector = tuple[float, ...]
EmbeddingClient = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class EmbeddingBatch:
    """Validated embeddings for an ordered collection of texts."""

    model: str
    dimension: int | None
    vectors: tuple[EmbeddingVector, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Embedding model must be a non-empty string.")

        if self.dimension is not None and (
            isinstance(self.dimension, bool)
            or not isinstance(self.dimension, int)
            or self.dimension < 1
        ):
            raise ValueError("Embedding dimension must be a positive integer or None.")

        if not isinstance(self.vectors, tuple):
            raise TypeError("Embedding vectors must be stored as a tuple.")

        if self.vectors and self.dimension is None:
            raise ValueError("Non-empty embeddings require a known dimension.")

        for vector in self.vectors:
            if not isinstance(vector, tuple):
                raise TypeError("Each embedding vector must be a tuple.")

            if len(vector) != self.dimension:
                raise ValueError("Embedding vector dimensions are inconsistent.")


class EmbeddingProvider(Protocol):
    """Interface implemented by embedding providers."""

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch:
        """Generate embeddings while preserving input order."""


def _get_field(item: Any, field: str, default: Any = None) -> Any:
    """Read a response field from either a mapping or an object."""

    if isinstance(item, Mapping):
        return item.get(field, default)

    return getattr(item, field, default)


def _validate_vector(
    raw_vector: Any,
    *,
    expected_dimension: int | None = None,
) -> EmbeddingVector:
    """Convert and validate one embedding vector."""

    if not isinstance(raw_vector, Sequence) or isinstance(raw_vector, (str, bytes, bytearray)):
        raise EmbeddingResponseError("Embedding vector must be a numeric sequence.")

    if not raw_vector:
        raise EmbeddingResponseError("Embedding vector cannot be empty.")

    values: list[float] = []

    for value in raw_vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EmbeddingResponseError("Embedding vectors must contain only numeric values.")

        numeric_value = float(value)

        if not math.isfinite(numeric_value):
            raise EmbeddingResponseError("Embedding vectors cannot contain NaN or infinite values.")

        values.append(numeric_value)

    vector = tuple(values)

    if expected_dimension is not None and len(vector) != expected_dimension:
        raise EmbeddingResponseError(
            f"expected {expected_dimension} dimensions, received {len(vector)}."
        )

    if not any(value != 0.0 for value in vector):
        raise EmbeddingResponseError("Embedding vector cannot contain only zeros.")

    return vector


def validate_embedding_vectors(
    raw_vectors: Sequence[Any],
    *,
    expected_dimension: int | None = None,
) -> tuple[EmbeddingVector, ...]:
    """Validate a collection of embedding vectors."""

    if not isinstance(raw_vectors, Sequence) or isinstance(raw_vectors, (str, bytes, bytearray)):
        raise EmbeddingResponseError("Embedding response must contain a vector sequence.")

    if not raw_vectors:
        return ()

    vectors = tuple(
        _validate_vector(vector, expected_dimension=expected_dimension) for vector in raw_vectors
    )

    dimensions = {len(vector) for vector in vectors}

    if len(dimensions) != 1:
        raise EmbeddingResponseError("Embedding response contains inconsistent vector dimensions.")

    return vectors


def _extract_response_vectors(response: Any, expected_count: int) -> tuple[Any, ...]:
    """Extract vectors and restore their original input order."""

    data = _get_field(response, "data")

    if not isinstance(data, Sequence) or isinstance(data, (str, bytes, bytearray)):
        raise EmbeddingResponseError(
            "Embedding provider response is missing a valid data sequence."
        )

    if len(data) != expected_count:
        raise EmbeddingResponseError(f"expected {expected_count} embeddings, received {len(data)}.")

    ordered: list[Any | None] = [None] * expected_count

    for position, item in enumerate(data):
        index = _get_field(item, "index", position)
        embedding = _get_field(item, "embedding")

        if isinstance(index, bool) or not isinstance(index, int):
            raise EmbeddingResponseError("Embedding response contains an invalid index.")

        if index < 0 or index >= expected_count:
            raise EmbeddingResponseError("Embedding response index is out of range.")

        if ordered[index] is not None:
            raise EmbeddingResponseError("Embedding response contains a duplicate index.")

        if embedding is None:
            raise EmbeddingResponseError(f"Embedding response has no embedding at index {index}.")

        ordered[index] = embedding

    if any(vector is None for vector in ordered):
        raise EmbeddingResponseError("Embedding response does not contain every requested vector.")

    return tuple(ordered)


class GeminiEmbeddingProvider:
    """Gemini embedding provider backed by LiteLLM.

    The client can be injected for testing or alternative integrations.
    The default client is imported lazily from LiteLLM.
    """

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        batch_size: int = 64,
        expected_dimension: int | None = None,
        client: EmbeddingClient | None = None,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise EmbeddingConfigurationError("Embedding model must be a non-empty string.")

        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 256
        ):
            raise EmbeddingConfigurationError("Batch size must be an integer between 1 and 256.")

        if expected_dimension is not None and (
            isinstance(expected_dimension, bool)
            or not isinstance(expected_dimension, int)
            or expected_dimension < 1
        ):
            raise EmbeddingConfigurationError(
                "Expected dimension must be a positive integer or None."
            )

        if api_key is not None and not isinstance(api_key, str):
            raise EmbeddingConfigurationError("API key must be a string or None.")

        if client is not None and not callable(client):
            raise EmbeddingConfigurationError("Embedding client must be callable.")

        self.model = model.strip()
        self.api_key = api_key.strip() if api_key else None
        self.batch_size = batch_size
        self.expected_dimension = expected_dimension
        self._client = client

    async def _get_client(self) -> EmbeddingClient:
        """Return the injected client or lazily load LiteLLM."""

        if self._client is not None:
            return self._client

        try:
            from litellm import aembedding
        except ImportError as exc:
            raise EmbeddingConfigurationError(
                "LiteLLM is required for Gemini embeddings. "
                "Install the project's declared LiteLLM dependency."
            ) from exc

        return aembedding

    async def _embed_batch(self, texts: Sequence[str]) -> tuple[EmbeddingVector, ...]:
        """Embed one batch and validate its response."""

        client = await self._get_client()

        arguments: dict[str, Any] = {
            "model": self.model,
            "input": list(texts),
        }

        if self.api_key:
            arguments["api_key"] = self.api_key

        try:
            response = await client(**arguments)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise EmbeddingError(f"Embedding request failed for model '{self.model}'.") from exc

        raw_vectors = _extract_response_vectors(response, len(texts))

        return validate_embedding_vectors(
            raw_vectors,
            expected_dimension=self.expected_dimension,
        )

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch:
        """Generate embeddings in batches, preserving document order."""

        if not isinstance(texts, Sequence) or isinstance(texts, (str, bytes, bytearray)):
            raise EmbeddingConfigurationError("Texts must be supplied as a sequence of strings.")

        normalized_texts: list[str] = []

        for index, text in enumerate(texts):
            if not isinstance(text, str):
                raise EmbeddingConfigurationError(f"Input at index {index} must be a string.")

            if not text.strip():
                raise ValueError(f"Input at index {index} cannot be empty.")

            normalized_texts.append(text)

        if not normalized_texts:
            return EmbeddingBatch(
                model=self.model,
                dimension=self.expected_dimension,
                vectors=(),
            )

        all_vectors: list[EmbeddingVector] = []
        established_dimension: int | None = None

        for start in range(0, len(normalized_texts), self.batch_size):
            batch_texts = normalized_texts[start : start + self.batch_size]
            batch_vectors = await self._embed_batch(batch_texts)

            batch_dimension = len(batch_vectors[0])

            if established_dimension is None:
                established_dimension = batch_dimension
            elif batch_dimension != established_dimension:
                raise EmbeddingResponseError("Embedding dimension changed between batches.")

            all_vectors.extend(batch_vectors)

        dimension = established_dimension

        if dimension is None:
            raise EmbeddingResponseError("Embedding provider returned no vectors.")

        if self.expected_dimension is not None and dimension != self.expected_dimension:
            raise EmbeddingResponseError(
                f"expected {self.expected_dimension} dimensions, received {dimension}."
            )

        return EmbeddingBatch(
            model=self.model,
            dimension=dimension,
            vectors=tuple(all_vectors),
        )
