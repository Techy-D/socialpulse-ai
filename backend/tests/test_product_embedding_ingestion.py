"""Tests for product embedding ingestion (fake provider, fake store, no I/O)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from app.analytics import product_embedding_ingestion as ingestion_module
from app.analytics.embedding_support import (
    EmbeddingDimensionMismatchError,
    content_hash,
    to_pgvector,
)
from app.analytics.product_embedding_ingestion import (
    ProductEmbeddingIngestionError,
    ProductEmbeddingIngestor,
)
from app.analytics.product_embedding_store import (
    ProductEmbeddingPartialWriteError,
    ProductEmbeddingRecord,
    ProductEmbeddingStoreError,
    StoredEmbeddingMeta,
)
from app.analytics.product_profile import ProductProfile, prepare_product_text
from app.nlp.topic_embeddings import EmbeddingError

WORKSPACE = "11111111-1111-4111-8111-111111111111"
OTHER_WORKSPACE = "22222222-2222-4222-8222-222222222222"
PRODUCT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PRODUCT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PRODUCT_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
PRODUCT_D = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
PRODUCT_MISSING = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
PRODUCT_BLANK = "ffffffff-ffff-4fff-8fff-ffffffffffff"
PRODUCT_FOREIGN = "99999999-9999-4999-8999-999999999999"
MODEL = "test-embedding-model"
DIMENSION = 3


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def product_row(
    product_id: str,
    name: str | None = "Trail Runner",
    *,
    description: str | None = "Lightweight trail shoe",
    category: str | None = "footwear",
    keywords: Any = "running, trail",
    workspace_id: str = WORKSPACE,
) -> dict[str, Any]:
    return {
        "id": product_id,
        "workspace_id": workspace_id,
        "name": name,
        "description": description,
        "category": category,
        "keywords": keywords,
    }


def profile_text(row: dict[str, Any]) -> str:
    profile = ProductProfile.from_row(row, workspace_id=WORKSPACE)
    assert profile is not None
    return prepare_product_text(profile)


def current_meta(row: dict[str, Any], *, dimension: int = DIMENSION) -> StoredEmbeddingMeta:
    return StoredEmbeddingMeta(
        product_id=row["id"],
        content_hash=content_hash(profile_text(row)),
        dimension=dimension,
    )


class FakeProvider:
    """Placeholder provider; the embed function is patched, so it is never called."""


class FakeEmbedder:
    """Stands in for embed_texts: deterministic vectors, records every call."""

    def __init__(self, *, dimension: int = DIMENSION, error: Exception | None = None) -> None:
        self.dimension = dimension
        self.error = error
        self.calls: list[SimpleNamespace] = []

    def vector(self, index: int) -> tuple[float, ...]:
        return tuple((index + 1) * (j + 1) / 10 for j in range(self.dimension))

    async def __call__(
        self,
        provider: Any,
        texts: Sequence[str],
        *,
        expected_model: str,
        expected_dimension: int | None,
    ) -> SimpleNamespace:
        self.calls.append(
            SimpleNamespace(
                provider=provider,
                texts=list(texts),
                model=expected_model,
                dimension=expected_dimension,
            )
        )
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            model=expected_model,
            vectors=tuple(self.vector(i) for i in range(len(texts))),
            dimension=self.dimension,
        )


class FakeStore:
    def __init__(
        self,
        rows: Sequence[dict[str, Any]] = (),
        meta: dict[str, StoredEmbeddingMeta] | None = None,
        upsert_error: Exception | None = None,
    ) -> None:
        self.rows = list(rows)
        self.meta = dict(meta or {})
        self.upsert_error = upsert_error
        self.fetch_calls: list[tuple[str, tuple[str, ...] | None]] = []
        self.meta_calls: list[tuple[str, str]] = []
        self.upserts: list[list[ProductEmbeddingRecord]] = []

    async def fetch_products(
        self, workspace_id: str, product_ids: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        self.fetch_calls.append((workspace_id, None if product_ids is None else tuple(product_ids)))
        wanted = None if product_ids is None else set(product_ids)
        return [row for row in self.rows if wanted is None or row.get("id") in wanted]

    async def fetch_embedding_meta(
        self, workspace_id: str, model: str
    ) -> dict[str, StoredEmbeddingMeta]:
        self.meta_calls.append((workspace_id, model))
        return dict(self.meta)

    async def upsert_embeddings(self, records: Sequence[ProductEmbeddingRecord]) -> None:
        if self.upsert_error is not None:
            raise self.upsert_error
        self.upserts.append(list(records))


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def embedder(monkeypatch: pytest.MonkeyPatch) -> FakeEmbedder:
    fake = FakeEmbedder()
    monkeypatch.setattr(ingestion_module, "embed_texts", fake)
    return fake


def make_ingestor(store: FakeStore, provider: FakeProvider) -> ProductEmbeddingIngestor:
    return ProductEmbeddingIngestor(
        provider=provider,
        store=store,  # type: ignore[arg-type]
        model=MODEL,
        expected_dimension=DIMENSION,
    )


# --------------------------------------------------------------------------
# New products
# --------------------------------------------------------------------------


def test_ingests_new_products(embedder: FakeEmbedder, provider: FakeProvider) -> None:
    row_a = product_row(PRODUCT_A, "Trail Runner")
    row_b = product_row(PRODUCT_B, "City Walker", keywords="walking, urban")
    store = FakeStore([row_a, row_b])

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert result.workspace_id == WORKSPACE
    assert result.model == MODEL
    assert result.dimension == DIMENSION
    assert result.embedded_product_ids == (PRODUCT_A, PRODUCT_B)
    assert result.unchanged_product_ids == ()
    assert result.skipped_product_ids == ()
    assert result.missing_product_ids == ()

    assert store.fetch_calls == [(WORKSPACE, None)]
    assert store.meta_calls == [(WORKSPACE, MODEL)]

    assert len(embedder.calls) == 1
    call = embedder.calls[0]
    assert call.provider is provider
    assert call.model == MODEL
    assert call.dimension == DIMENSION
    assert call.texts == [profile_text(row_a), profile_text(row_b)]

    assert len(store.upserts) == 1
    records = store.upserts[0]
    assert [r.product_id for r in records] == [PRODUCT_A, PRODUCT_B]
    for index, (record, row) in enumerate(zip(records, (row_a, row_b))):
        assert record.workspace_id == WORKSPACE
        assert record.embedding_model == MODEL
        assert record.dimension == DIMENSION
        assert record.source_text == profile_text(row)
        assert record.content_hash == content_hash(profile_text(row))
        assert record.embedding == to_pgvector(embedder.vector(index))


def test_ingest_product_normalizes_uuid_inputs(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    store = FakeStore([product_row(PRODUCT_A)])

    result = run(make_ingestor(store, provider).ingest_product(UUID(WORKSPACE), UUID(PRODUCT_A)))

    assert store.fetch_calls == [(WORKSPACE, (PRODUCT_A,))]
    assert result.embedded_product_ids == (PRODUCT_A,)


def test_empty_product_id_list_does_nothing(embedder: FakeEmbedder, provider: FakeProvider) -> None:
    store = FakeStore([product_row(PRODUCT_A)])

    result = run(make_ingestor(store, provider).ingest(WORKSPACE, []))

    assert result.dimension is None
    assert result.embedded_product_ids == ()
    assert store.fetch_calls == []
    assert embedder.calls == []
    assert store.upserts == []


# --------------------------------------------------------------------------
# Unchanged / changed / force
# --------------------------------------------------------------------------


def test_unchanged_products_are_skipped_without_embedding_or_writes(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    row = product_row(PRODUCT_A)
    store = FakeStore([row], meta={PRODUCT_A: current_meta(row)})

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert result.unchanged_product_ids == (PRODUCT_A,)
    assert result.embedded_product_ids == ()
    assert result.dimension is None
    assert embedder.calls == []
    assert store.upserts == []


def test_changed_content_triggers_reembedding(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    row = product_row(PRODUCT_A)
    stale = StoredEmbeddingMeta(product_id=PRODUCT_A, content_hash="stale", dimension=DIMENSION)
    store = FakeStore([row], meta={PRODUCT_A: stale})

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert result.embedded_product_ids == (PRODUCT_A,)
    assert result.unchanged_product_ids == ()
    assert len(embedder.calls) == 1
    assert store.upserts[0][0].content_hash == content_hash(profile_text(row))


def test_only_changed_products_are_embedded_in_a_mixed_batch(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    row_a = product_row(PRODUCT_A)
    row_b = product_row(PRODUCT_B, "City Walker", keywords="walking")
    store = FakeStore([row_a, row_b], meta={PRODUCT_A: current_meta(row_a)})

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert result.unchanged_product_ids == (PRODUCT_A,)
    assert result.embedded_product_ids == (PRODUCT_B,)
    assert embedder.calls[0].texts == [profile_text(row_b)]
    assert [r.product_id for r in store.upserts[0]] == [PRODUCT_B]


def test_stored_dimension_mismatch_for_same_product_triggers_reembedding(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    row = product_row(PRODUCT_A)
    store = FakeStore([row], meta={PRODUCT_A: current_meta(row, dimension=5)})

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert result.embedded_product_ids == (PRODUCT_A,)
    assert store.upserts[0][0].dimension == DIMENSION


def test_force_reembeds_unchanged_products(embedder: FakeEmbedder, provider: FakeProvider) -> None:
    row = product_row(PRODUCT_A)
    store = FakeStore([row], meta={PRODUCT_A: current_meta(row)})

    result = run(make_ingestor(store, provider).ingest_product(WORKSPACE, PRODUCT_A, force=True))

    assert result.embedded_product_ids == (PRODUCT_A,)
    assert result.unchanged_product_ids == ()
    assert len(embedder.calls) == 1
    assert len(store.upserts) == 1


# --------------------------------------------------------------------------
# Duplicates
# --------------------------------------------------------------------------


def test_duplicate_requested_ids_are_deduplicated(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    store = FakeStore(
        [product_row(PRODUCT_A), product_row(PRODUCT_B, "City Walker", keywords="walking")]
    )

    result = run(
        make_ingestor(store, provider).ingest(WORKSPACE, [PRODUCT_A, PRODUCT_A, PRODUCT_B])
    )

    assert store.fetch_calls == [(WORKSPACE, (PRODUCT_A, PRODUCT_B))]
    assert result.embedded_product_ids == (PRODUCT_A, PRODUCT_B)
    assert result.missing_product_ids == ()


def test_duplicate_rows_for_one_product_are_embedded_once(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    row = product_row(PRODUCT_A)
    store = FakeStore([row, dict(row)])

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert result.embedded_product_ids == (PRODUCT_A,)
    assert len(embedder.calls[0].texts) == 1
    assert len(store.upserts[0]) == 1


def test_identical_profile_texts_are_embedded_once_and_stored_per_product(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    row_c = product_row(PRODUCT_C)
    row_d = product_row(PRODUCT_D)  # Same content, different product.
    assert profile_text(row_c) == profile_text(row_d)
    store = FakeStore([row_c, row_d])

    result = run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert embedder.calls[0].texts == [profile_text(row_c)]
    assert result.embedded_product_ids == (PRODUCT_C, PRODUCT_D)
    records = store.upserts[0]
    assert [r.product_id for r in records] == [PRODUCT_C, PRODUCT_D]
    assert records[0].embedding == records[1].embedding == to_pgvector(embedder.vector(0))


# --------------------------------------------------------------------------
# Missing and unusable products
# --------------------------------------------------------------------------


def test_missing_and_unusable_products_are_reported(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    store = FakeStore(
        [
            product_row(PRODUCT_A),
            product_row(PRODUCT_BLANK, None, description="  ", category="footwear", keywords=""),
            product_row(PRODUCT_FOREIGN, workspace_id=OTHER_WORKSPACE),
        ]
    )

    result = run(
        make_ingestor(store, provider).ingest(
            WORKSPACE, [PRODUCT_A, PRODUCT_MISSING, PRODUCT_BLANK, PRODUCT_FOREIGN]
        )
    )

    assert result.embedded_product_ids == (PRODUCT_A,)
    assert result.skipped_product_ids == (PRODUCT_BLANK, PRODUCT_FOREIGN)
    assert result.missing_product_ids == (PRODUCT_MISSING,)
    assert len(embedder.calls[0].texts) == 1


def test_nothing_embeddable_means_no_embedding_or_writes(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    store = FakeStore([product_row(PRODUCT_BLANK, None, description=None, keywords=None)])

    result = run(make_ingestor(store, provider).ingest(WORKSPACE, [PRODUCT_BLANK]))

    assert result.skipped_product_ids == (PRODUCT_BLANK,)
    assert result.embedded_product_ids == ()
    assert result.dimension is None
    assert embedder.calls == []
    assert store.upserts == []


# --------------------------------------------------------------------------
# Failures
# --------------------------------------------------------------------------


def test_provider_failure_writes_nothing_and_hides_details(
    monkeypatch: pytest.MonkeyPatch, provider: FakeProvider
) -> None:
    cause = EmbeddingError("SECRET provider detail")
    embedder = FakeEmbedder(error=cause)
    monkeypatch.setattr(ingestion_module, "embed_texts", embedder)
    store = FakeStore([product_row(PRODUCT_A)])

    with pytest.raises(ProductEmbeddingIngestionError) as exc_info:
        run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert "nothing was stored" in str(exc_info.value)
    assert "SECRET" not in str(exc_info.value)
    assert exc_info.value.__cause__ is cause
    assert len(embedder.calls) == 1
    assert store.upserts == []


def test_stored_dimension_conflict_is_rejected_without_writes(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    other = StoredEmbeddingMeta(product_id=PRODUCT_B, content_hash="h", dimension=5)
    store = FakeStore([product_row(PRODUCT_A)], meta={PRODUCT_B: other})

    with pytest.raises(EmbeddingDimensionMismatchError, match="1 stored embeddings"):
        run(make_ingestor(store, provider).ingest(WORKSPACE, [PRODUCT_A]))

    assert store.upserts == []


def test_stored_embeddings_with_matching_dimension_do_not_conflict(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    other = StoredEmbeddingMeta(product_id=PRODUCT_B, content_hash="h", dimension=DIMENSION)
    store = FakeStore([product_row(PRODUCT_A)], meta={PRODUCT_B: other})

    result = run(make_ingestor(store, provider).ingest(WORKSPACE, [PRODUCT_A]))

    assert result.embedded_product_ids == (PRODUCT_A,)
    assert len(store.upserts) == 1


def test_partial_write_error_propagates_unchanged(
    embedder: FakeEmbedder, provider: FakeProvider
) -> None:
    error = ProductEmbeddingPartialWriteError([PRODUCT_A], 2)
    store = FakeStore(
        [product_row(PRODUCT_A), product_row(PRODUCT_B, "City Walker", keywords="walking")],
        upsert_error=error,
    )

    with pytest.raises(ProductEmbeddingPartialWriteError) as exc_info:
        run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert exc_info.value is error
    assert exc_info.value.written_product_ids == (PRODUCT_A,)
    assert exc_info.value.total == 2


def test_store_write_error_propagates(embedder: FakeEmbedder, provider: FakeProvider) -> None:
    error = ProductEmbeddingStoreError("request failed")
    store = FakeStore([product_row(PRODUCT_A)], upsert_error=error)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(make_ingestor(store, provider).ingest(WORKSPACE))

    assert exc_info.value is error
