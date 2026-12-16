"""Supabase (PostgREST) access for product rows and product embeddings.

Uses the service role like auth.py, so every query filters by workspace_id.
Error messages never include response bodies or request details.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

_PAGE_SIZE = 500
_ID_CHUNK = 100
_WRITE_CHUNK = 100

PRODUCT_COLUMNS = "id,workspace_id,name,description,category,keywords"


class ProductEmbeddingStoreError(RuntimeError):
    """Raised when product or embedding storage cannot be read or written."""


class ProductEmbeddingPartialWriteError(ProductEmbeddingStoreError):
    """Raised when a later upsert chunk fails after earlier chunks were committed.

    Each chunk is a separate request and transaction, so the earlier chunks
    stay stored. Re-running ingestion is safe: it upserts, and stored products
    whose content hash is unchanged are skipped.
    """

    def __init__(self, written_product_ids: Sequence[str], total: int) -> None:
        self.written_product_ids = tuple(written_product_ids)
        self.total = total
        super().__init__(
            f"upsert failed after {len(self.written_product_ids)} of {total} embeddings were stored"
        )


@dataclass(frozen=True, slots=True)
class StoredEmbeddingMeta:
    product_id: str
    content_hash: str
    dimension: int


@dataclass(frozen=True, slots=True)
class ProductEmbeddingRecord:
    workspace_id: str
    product_id: str
    embedding_model: str
    dimension: int
    content_hash: str
    source_text: str
    embedding: str  # pgvector text literal


def _uuid(value: str) -> str:
    return str(UUID(str(value)))


class ProductEmbeddingStore:
    def __init__(self, *, timeout: float = 20.0) -> None:
        self._timeout = timeout

    def _client(self) -> httpx.AsyncClient:
        if not settings.supabase_url or not settings.supabase_service_role_key:
            logger.error("Product embedding store: Supabase configuration is missing")
            raise ProductEmbeddingStoreError("Supabase configuration is missing")

        key = settings.supabase_service_role_key
        return httpx.AsyncClient(
            base_url=f"{settings.supabase_url.rstrip('/')}/rest/v1/",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=self._timeout,
        )

    @staticmethod
    async def _send(
        client: httpx.AsyncClient, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        try:
            response = await client.request(method, path, **kwargs)
        except httpx.RequestError as exc:
            logger.error("Product embedding request failed: %s", type(exc).__name__)
            raise ProductEmbeddingStoreError("request failed") from None

        if response.status_code not in (200, 201, 204):
            logger.error("Product embedding request failed: HTTP %s", response.status_code)
            raise ProductEmbeddingStoreError("request failed")
        return response

    @staticmethod
    def _rows(response: httpx.Response) -> list[Mapping[str, Any]]:
        try:
            rows = response.json()
        except ValueError:
            raise ProductEmbeddingStoreError("unreadable response") from None
        if not isinstance(rows, list):
            raise ProductEmbeddingStoreError("unexpected response shape")
        return rows

    async def _paged(
        self, client: httpx.AsyncClient, path: str, params: dict[str, str]
    ) -> list[Mapping[str, Any]]:
        results: list[Mapping[str, Any]] = []
        offset = 0
        while True:
            page = self._rows(
                await self._send(
                    client,
                    "GET",
                    path,
                    params={
                        **params,
                        "order": "id.asc",
                        "limit": str(_PAGE_SIZE),
                        "offset": str(offset),
                    },
                )
            )
            results.extend(page)
            if len(page) < _PAGE_SIZE:
                return results
            offset += _PAGE_SIZE

    async def fetch_products(
        self, workspace_id: str, product_ids: Sequence[str] | None = None
    ) -> list[Mapping[str, Any]]:
        """Fetch products of one workspace, optionally limited to given ids."""
        workspace_id = _uuid(workspace_id)
        base = {"select": PRODUCT_COLUMNS, "workspace_id": f"eq.{workspace_id}"}

        async with self._client() as client:
            if product_ids is None:
                return await self._paged(client, "products", base)

            ids = [_uuid(pid) for pid in product_ids]
            rows: list[Mapping[str, Any]] = []
            for start in range(0, len(ids), _ID_CHUNK):
                chunk = ids[start : start + _ID_CHUNK]
                rows.extend(
                    await self._paged(client, "products", {**base, "id": f"in.({','.join(chunk)})"})
                )
            return rows

    async def fetch_embedding_meta(
        self, workspace_id: str, model: str
    ) -> dict[str, StoredEmbeddingMeta]:
        """Return stored hash/dimension per product for a workspace and model."""
        workspace_id = _uuid(workspace_id)
        params = {
            "select": "id,product_id,content_hash,dimension",
            "workspace_id": f"eq.{workspace_id}",
            "embedding_model": f"eq.{model}",
        }
        async with self._client() as client:
            rows = await self._paged(client, "product_embeddings", params)

        meta: dict[str, StoredEmbeddingMeta] = {}
        for row in rows:
            try:
                item = StoredEmbeddingMeta(
                    product_id=str(row["product_id"]),
                    content_hash=str(row["content_hash"]),
                    dimension=int(row["dimension"]),
                )
            except (KeyError, TypeError, ValueError):
                raise ProductEmbeddingStoreError("unexpected embedding row shape") from None
            meta[item.product_id] = item
        return meta

    async def fetch_embedding(
        self, workspace_id: str, product_id: str, model: str
    ) -> tuple[str, tuple[float, ...]] | None:
        """Return (content_hash, vector) for one product and model, if stored."""
        params = {
            "select": "content_hash,embedding",
            "workspace_id": f"eq.{_uuid(workspace_id)}",
            "product_id": f"eq.{_uuid(product_id)}",
            "embedding_model": f"eq.{model}",
            "limit": "1",
        }
        async with self._client() as client:
            rows = self._rows(await self._send(client, "GET", "product_embeddings", params=params))

        if not rows:
            return None

        try:
            raw = rows[0]["embedding"]
            # pgvector values are returned as text literals.
            values = json.loads(raw) if isinstance(raw, str) else raw
            return str(rows[0]["content_hash"]), tuple(float(value) for value in values)
        except (KeyError, TypeError, ValueError):
            raise ProductEmbeddingStoreError("unexpected embedding row shape") from None

    async def upsert_embeddings(self, records: Sequence[ProductEmbeddingRecord]) -> None:
        """Idempotent upsert keyed by (workspace_id, product_id, embedding_model).

        Not atomic across chunks: each chunk of _WRITE_CHUNK rows is its own
        request. If a later chunk fails, earlier chunks remain committed and
        ProductEmbeddingPartialWriteError reports which products were stored.
        Only a single chunk is all-or-nothing.
        """
        if not records:
            return

        now = datetime.now(UTC).isoformat()
        payload = [
            {
                "workspace_id": _uuid(r.workspace_id),
                "product_id": _uuid(r.product_id),
                "embedding_model": r.embedding_model,
                "dimension": r.dimension,
                "content_hash": r.content_hash,
                "source_text": r.source_text,
                "embedding": r.embedding,
                "updated_at": now,
            }
            for r in records
        ]

        written: list[str] = []
        async with self._client() as client:
            for start in range(0, len(payload), _WRITE_CHUNK):
                chunk = payload[start : start + _WRITE_CHUNK]
                try:
                    await self._send(
                        client,
                        "POST",
                        "product_embeddings",
                        params={"on_conflict": "workspace_id,product_id,embedding_model"},
                        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
                        json=chunk,
                    )
                except ProductEmbeddingStoreError:
                    if written:
                        logger.error(
                            "Product embedding upsert partially applied: %s of %s stored",
                            len(written),
                            len(payload),
                        )
                        raise ProductEmbeddingPartialWriteError(written, len(payload)) from None
                    raise
                written.extend(row["product_id"] for row in chunk)
