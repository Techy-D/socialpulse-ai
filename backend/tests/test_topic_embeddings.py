"""Tests for provider-independent topic embedding contracts."""

from __future__ import annotations

import math
from typing import Any

import pytest

from app.nlp.topic_embeddings import (
    EmbeddingConfigurationError,
    EmbeddingError,
    EmbeddingResponseError,
    GeminiEmbeddingProvider,
)


class FakeEmbeddingClient:
    """Async fake that records requests and returns configured responses."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("No fake response configured.")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def response(*vectors: list[float]) -> dict[str, Any]:
    return {"data": [{"index": index, "embedding": vector} for index, vector in enumerate(vectors)]}


def make_provider(
    client: FakeEmbeddingClient,
    **kwargs: Any,
) -> GeminiEmbeddingProvider:
    return GeminiEmbeddingProvider(
        model="gemini/gemini-embedding-001",
        client=client,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_embed_returns_vectors_in_input_order() -> None:
    client = FakeEmbeddingClient(
        [
            {
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ]
            }
        ]
    )
    provider = make_provider(client)

    result = await provider.embed(["first document", "second document"])

    assert result.model == "gemini/gemini-embedding-001"
    assert result.dimension == 2
    assert result.vectors == ((0.1, 0.2), (0.3, 0.4))


@pytest.mark.asyncio
async def test_embed_empty_input_returns_empty_batch_without_api_call() -> None:
    client = FakeEmbeddingClient()
    provider = make_provider(client)

    result = await provider.embed([])

    assert result.vectors == ()
    assert result.dimension is None
    assert result.model == "gemini/gemini-embedding-001"
    assert client.calls == []


@pytest.mark.asyncio
async def test_embed_empty_input_preserves_configured_dimension() -> None:
    client = FakeEmbeddingClient()
    provider = make_provider(client, expected_dimension=768)

    result = await provider.embed([])

    assert result.vectors == ()
    assert result.dimension == 768
    assert client.calls == []


@pytest.mark.asyncio
async def test_embed_splits_requests_into_configured_batches() -> None:
    client = FakeEmbeddingClient(
        [
            response([1.0, 0.0], [0.0, 1.0]),
            response([0.5, 0.5]),
        ]
    )
    provider = make_provider(client, batch_size=2)

    result = await provider.embed(["one", "two", "three"])

    assert len(client.calls) == 2
    assert client.calls[0]["input"] == ["one", "two"]
    assert client.calls[1]["input"] == ["three"]
    assert len(result.vectors) == 3
    assert result.dimension == 2


@pytest.mark.asyncio
async def test_embed_rejects_wrong_number_of_response_records() -> None:
    client = FakeEmbeddingClient([response([1.0, 0.0])])
    provider = make_provider(client)

    with pytest.raises(EmbeddingResponseError, match="expected 2"):
        await provider.embed(["one", "two"])


@pytest.mark.asyncio
async def test_embed_rejects_duplicate_response_indices() -> None:
    client = FakeEmbeddingClient(
        [
            {
                "data": [
                    {"index": 0, "embedding": [1.0, 0.0]},
                    {"index": 0, "embedding": [0.0, 1.0]},
                ]
            }
        ]
    )
    provider = make_provider(client)

    with pytest.raises(EmbeddingResponseError, match="duplicate index"):
        await provider.embed(["one", "two"])


@pytest.mark.asyncio
async def test_embed_rejects_out_of_range_response_index() -> None:
    client = FakeEmbeddingClient(
        [
            {
                "data": [
                    {"index": 0, "embedding": [1.0, 0.0]},
                    {"index": 2, "embedding": [0.0, 1.0]},
                ]
            }
        ]
    )
    provider = make_provider(client)

    with pytest.raises(EmbeddingResponseError, match="out of range"):
        await provider.embed(["one", "two"])


@pytest.mark.asyncio
async def test_embed_rejects_missing_embedding_field() -> None:
    client = FakeEmbeddingClient(
        [
            {
                "data": [
                    {"index": 0, "embedding": [1.0, 0.0]},
                    {"index": 1},
                ]
            }
        ]
    )
    provider = make_provider(client)

    with pytest.raises(EmbeddingResponseError, match="no embedding"):
        await provider.embed(["one", "two"])


@pytest.mark.asyncio
async def test_embed_rejects_wrong_vector_dimension() -> None:
    client = FakeEmbeddingClient([response([1.0, 0.0])])
    provider = make_provider(client, expected_dimension=3)

    with pytest.raises(EmbeddingResponseError, match="expected 3"):
        await provider.embed(["one"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_vector",
    [
        [True, 0.2],
        [math.nan, 0.2],
        [math.inf, 0.2],
        [0.0, 0.0],
        ["not-a-number", 0.2],
    ],
)
async def test_embed_rejects_invalid_vector_values(
    invalid_vector: list[Any],
) -> None:
    client = FakeEmbeddingClient([response(invalid_vector)])
    provider = make_provider(client)

    with pytest.raises(EmbeddingResponseError):
        await provider.embed(["one"])


@pytest.mark.asyncio
async def test_embed_rejects_dimension_changes_between_batches() -> None:
    client = FakeEmbeddingClient(
        [
            response([1.0, 0.0]),
            response([0.1, 0.2, 0.3]),
        ]
    )
    provider = make_provider(client, batch_size=1)

    with pytest.raises(EmbeddingResponseError, match="changed between"):
        await provider.embed(["one", "two"])


@pytest.mark.asyncio
async def test_embed_wraps_provider_errors() -> None:
    client = FakeEmbeddingClient([RuntimeError("provider unavailable")])
    provider = make_provider(client)

    with pytest.raises(EmbeddingError, match="request failed"):
        await provider.embed(["one"])


@pytest.mark.asyncio
async def test_embed_rejects_blank_text_before_calling_provider() -> None:
    client = FakeEmbeddingClient()
    provider = make_provider(client)

    with pytest.raises(ValueError, match="cannot be empty"):
        await provider.embed(["   "])

    assert client.calls == []


def test_provider_rejects_invalid_batch_size() -> None:
    with pytest.raises(EmbeddingConfigurationError):
        GeminiEmbeddingProvider(
            model="gemini/gemini-embedding-001",
            batch_size=0,
        )


def test_provider_rejects_invalid_expected_dimension() -> None:
    with pytest.raises(EmbeddingConfigurationError):
        GeminiEmbeddingProvider(
            model="gemini/gemini-embedding-001",
            expected_dimension=True,
        )
