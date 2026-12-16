"""Ingest product profiles and store their embeddings.

Callers must authorise workspace access first (see require_workspace in auth.py).
Embeddings are generated for all changed products before anything is written,
so an embedding failure leaves stored data untouched.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.analytics.embedding_support import (
    EmbeddingDimensionMismatchError,
    build_embedding_provider,
    configured_embedding_model,
    content_hash,
    embed_texts,
    to_pgvector,
)
from app.analytics.product_embedding_store import ProductEmbeddingRecord, ProductEmbeddingStore
from app.analytics.product_profile import ProductProfile, prepare_product_text
from app.core.config import settings
from app.nlp.topic_embeddings import EmbeddingError, EmbeddingProvider


class ProductEmbeddingIngestionError(RuntimeError):
    """Raised when embeddings could not be generated; nothing was stored."""


@dataclass(frozen=True, slots=True)
class ProductEmbeddingIngestionResult:
    workspace_id: str
    model: str
    dimension: int | None
    embedded_product_ids: tuple[str, ...] = ()
    unchanged_product_ids: tuple[str, ...] = ()
    skipped_product_ids: tuple[str, ...] = ()  # nothing usable to embed
    missing_product_ids: tuple[str, ...] = ()  # not found in this workspace


def _as_uuid(value: UUID | str) -> str:
    return str(UUID(str(value)))


class ProductEmbeddingIngestor:
    def __init__(
        self,
        *,
        provider: EmbeddingProvider | None = None,
        store: ProductEmbeddingStore | None = None,
        model: str | None = None,
        expected_dimension: int | None = None,
    ) -> None:
        self._model = (model or configured_embedding_model()).strip()
        self._provider = provider
        self._store = store or ProductEmbeddingStore()
        self._expected_dimension = (
            expected_dimension
            if expected_dimension is not None
            else settings.topic_embedding_dimensions
        )

    def _get_provider(self) -> EmbeddingProvider:
        if self._provider is None:
            self._provider = build_embedding_provider()
        return self._provider

    async def ingest_product(
        self, workspace_id: UUID | str, product_id: UUID | str, *, force: bool = False
    ) -> ProductEmbeddingIngestionResult:
        return await self.ingest(workspace_id, [product_id], force=force)

    async def ingest(
        self,
        workspace_id: UUID | str,
        product_ids: Sequence[UUID | str] | None = None,
        *,
        force: bool = False,
    ) -> ProductEmbeddingIngestionResult:
        """Embed products (all in the workspace when product_ids is None).

        Unchanged products are skipped unless force=True. Re-running is idempotent.
        """
        workspace = _as_uuid(workspace_id)

        requested: tuple[str, ...] | None = None
        if product_ids is not None:
            requested = tuple(dict.fromkeys(_as_uuid(pid) for pid in product_ids))
            if not requested:
                return ProductEmbeddingIngestionResult(workspace, self._model, None)

        rows = await self._store.fetch_products(workspace, requested)

        profiles: list[ProductProfile] = []
        skipped: list[str] = []
        seen: set[str] = set()
        for row in rows:
            profile = ProductProfile.from_row(row, workspace_id=workspace)
            if profile is None:
                if row.get("id"):
                    skipped.append(str(row["id"]))
                continue
            if profile.product_id not in seen:
                seen.add(profile.product_id)
                profiles.append(profile)

        found = seen | set(skipped)
        missing = tuple(pid for pid in (requested or ()) if pid not in found)

        existing = await self._store.fetch_embedding_meta(workspace, self._model)

        pending: list[tuple[ProductProfile, str, str]] = []
        unchanged: list[str] = []
        for profile in profiles:
            text = prepare_product_text(profile)
            digest = content_hash(text)
            stored = existing.get(profile.product_id)
            up_to_date = (
                stored is not None
                and stored.content_hash == digest
                and (
                    self._expected_dimension is None or stored.dimension == self._expected_dimension
                )
            )
            if up_to_date and not force:
                unchanged.append(profile.product_id)
            else:
                pending.append((profile, text, digest))

        if not pending:
            return ProductEmbeddingIngestionResult(
                workspace,
                self._model,
                None,
                unchanged_product_ids=tuple(unchanged),
                skipped_product_ids=tuple(skipped),
                missing_product_ids=missing,
            )

        # Identical texts are embedded once.
        unique_texts = list(dict.fromkeys(text for _, text, _ in pending))
        try:
            batch = await embed_texts(
                self._get_provider(),
                unique_texts,
                expected_model=self._model,
                expected_dimension=self._expected_dimension,
            )
        except EmbeddingError as exc:
            raise ProductEmbeddingIngestionError(
                "Product embedding generation failed; nothing was stored."
            ) from exc

        dimension = batch.dimension
        assert dimension is not None  # guaranteed by embed_texts

        # Never mix dimensions for one model in a workspace.
        rewritten = {profile.product_id for profile, _, _ in pending}
        conflicts = [
            pid
            for pid, meta in existing.items()
            if pid not in rewritten and meta.dimension != dimension
        ]
        if conflicts:
            raise EmbeddingDimensionMismatchError(
                f"{len(conflicts)} stored embeddings for model '{self._model}' use a different "
                f"dimension than {dimension}; re-embed all products of the workspace together."
            )

        vectors = dict(zip(unique_texts, batch.vectors))
        records = [
            ProductEmbeddingRecord(
                workspace_id=workspace,
                product_id=profile.product_id,
                embedding_model=self._model,
                dimension=dimension,
                content_hash=digest,
                source_text=text,
                embedding=to_pgvector(vectors[text]),
            )
            for profile, text, digest in pending
        ]
        await self._store.upsert_embeddings(records)

        return ProductEmbeddingIngestionResult(
            workspace,
            self._model,
            dimension,
            embedded_product_ids=tuple(profile.product_id for profile, _, _ in pending),
            unchanged_product_ids=tuple(unchanged),
            skipped_product_ids=tuple(skipped),
            missing_product_ids=missing,
        )
