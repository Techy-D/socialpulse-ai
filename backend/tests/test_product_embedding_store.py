"""Tests for the Supabase product embedding store (httpx.MockTransport, no network)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.analytics import product_embedding_store as store_module
from app.analytics.product_embedding_store import (
    PRODUCT_COLUMNS,
    ProductEmbeddingPartialWriteError,
    ProductEmbeddingRecord,
    ProductEmbeddingStore,
    ProductEmbeddingStoreError,
    StoredEmbeddingMeta,
)

SUPABASE_URL = "https://project.supabase.co"
SERVICE_KEY = "service-role-key-SECRET"
SECRET_BODY = "SECRET-DB-DETAIL postgres://user:pass@db.internal"
WORKSPACE = "11111111-1111-4111-8111-111111111111"
PRODUCT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
MODEL = "test-embedding-model"

Handler = Callable[[httpx.Request], httpx.Response]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def uuid_of(number: int) -> str:
    return str(UUID(int=number))


@pytest.fixture
def make_store(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Handler], tuple[ProductEmbeddingStore, list[httpx.Request]]]:
    monkeypatch.setattr(store_module.settings, "supabase_url", SUPABASE_URL)
    monkeypatch.setattr(store_module.settings, "supabase_service_role_key", SERVICE_KEY)
    real_client = httpx.AsyncClient

    def build(handler: Handler) -> tuple[ProductEmbeddingStore, list[httpx.Request]]:
        requests: list[httpx.Request] = []

        def recording(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handler(request)

        transport = httpx.MockTransport(recording)
        monkeypatch.setattr(
            store_module.httpx,
            "AsyncClient",
            lambda **kwargs: real_client(transport=transport, **kwargs),
        )
        return ProductEmbeddingStore(), requests

    return build


def make_record(number: int) -> ProductEmbeddingRecord:
    return ProductEmbeddingRecord(
        workspace_id=WORKSPACE,
        product_id=uuid_of(number),
        embedding_model=MODEL,
        dimension=3,
        content_hash=f"hash-{number}",
        source_text=f"Product: item {number}",
        embedding="[0.1,0.2,0.3]",
    )


def assert_no_leaks(exc: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    for secret in ("SECRET", SERVICE_KEY, "postgres://"):
        assert secret not in str(exc)
        assert secret not in repr(exc)
        assert secret not in caplog.text


# --------------------------------------------------------------------------
# Products
# --------------------------------------------------------------------------


def test_fetch_products_filters_by_workspace_and_sends_auth_headers(make_store) -> None:
    rows = [{"id": PRODUCT_A, "workspace_id": WORKSPACE, "name": "Trail Runner"}]
    store, requests = make_store(lambda request: httpx.Response(200, json=rows))

    result = run(store.fetch_products(WORKSPACE))

    assert result == rows
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == "/rest/v1/products"
    params = request.url.params
    assert params["workspace_id"] == f"eq.{WORKSPACE}"
    assert params["select"] == PRODUCT_COLUMNS
    assert params["order"] == "id.asc"
    assert params["limit"] == "500"
    assert params["offset"] == "0"
    assert "id" not in params
    assert request.headers["apikey"] == SERVICE_KEY
    assert request.headers["authorization"] == f"Bearer {SERVICE_KEY}"


def test_workspace_id_is_normalized_and_invalid_ids_make_no_request(make_store) -> None:
    store, requests = make_store(lambda request: httpx.Response(200, json=[]))

    run(store.fetch_products(WORKSPACE.upper()))
    assert requests[0].url.params["workspace_id"] == f"eq.{WORKSPACE}"

    with pytest.raises(ValueError):
        run(store.fetch_products("not-a-uuid"))
    with pytest.raises(ValueError):
        run(store.fetch_products(WORKSPACE, ["not-a-uuid"]))
    assert len(requests) == 1


def test_fetch_products_paginates_until_a_short_page(make_store) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        count = 500 if offset == 0 else 2
        return httpx.Response(200, json=[{"id": uuid_of(offset + i + 1)} for i in range(count)])

    store, requests = make_store(handler)

    result = run(store.fetch_products(WORKSPACE))

    assert len(result) == 502
    assert [r.url.params["offset"] for r in requests] == ["0", "500"]
    assert all(r.url.params["workspace_id"] == f"eq.{WORKSPACE}" for r in requests)


def test_fetch_products_requests_another_page_after_a_full_page(make_store) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["offset"] == "0":
            return httpx.Response(200, json=[{"id": uuid_of(i + 1)} for i in range(500)])
        return httpx.Response(200, json=[])

    store, requests = make_store(handler)

    assert len(run(store.fetch_products(WORKSPACE))) == 500
    assert len(requests) == 2


def test_fetch_products_chunks_ids_and_keeps_workspace_filter(make_store) -> None:
    ids = [uuid_of(i + 1) for i in range(250)]
    store, requests = make_store(lambda request: httpx.Response(200, json=[]))

    run(store.fetch_products(WORKSPACE, ids))

    assert len(requests) == 3
    chunks = []
    for request in requests:
        value = request.url.params["id"]
        assert value.startswith("in.(") and value.endswith(")")
        assert request.url.params["workspace_id"] == f"eq.{WORKSPACE}"
        chunks.append(value[4:-1].split(","))
    assert [len(chunk) for chunk in chunks] == [100, 100, 50]
    assert [pid for chunk in chunks for pid in chunk] == ids


def test_fetch_products_with_empty_id_list_makes_no_request(make_store) -> None:
    store, requests = make_store(lambda request: httpx.Response(200, json=[]))

    assert run(store.fetch_products(WORKSPACE, [])) == []
    assert requests == []


# --------------------------------------------------------------------------
# Embeddings
# --------------------------------------------------------------------------


def test_fetch_embedding_meta_returns_typed_metadata(make_store) -> None:
    rows = [
        {"id": "1", "product_id": PRODUCT_A, "content_hash": "h1", "dimension": 3},
        {"id": "2", "product_id": uuid_of(2), "content_hash": "h2", "dimension": "3"},
    ]
    store, requests = make_store(lambda request: httpx.Response(200, json=rows))

    meta = run(store.fetch_embedding_meta(WORKSPACE, MODEL))

    assert meta == {
        PRODUCT_A: StoredEmbeddingMeta(product_id=PRODUCT_A, content_hash="h1", dimension=3),
        uuid_of(2): StoredEmbeddingMeta(product_id=uuid_of(2), content_hash="h2", dimension=3),
    }
    request = requests[0]
    assert request.url.path == "/rest/v1/product_embeddings"
    assert request.url.params["workspace_id"] == f"eq.{WORKSPACE}"
    assert request.url.params["embedding_model"] == f"eq.{MODEL}"
    assert request.url.params["select"] == "id,product_id,content_hash,dimension"


def test_fetch_embedding_meta_empty_result(make_store) -> None:
    store, _ = make_store(lambda request: httpx.Response(200, json=[]))

    assert run(store.fetch_embedding_meta(WORKSPACE, MODEL)) == {}


@pytest.mark.parametrize(
    "row",
    [
        {"product_id": PRODUCT_A, "dimension": 3},
        {"product_id": PRODUCT_A, "content_hash": "h", "dimension": "not-a-number"},
        {"product_id": PRODUCT_A, "content_hash": "h", "dimension": None},
    ],
)
def test_fetch_embedding_meta_rejects_malformed_rows(make_store, row: dict[str, Any]) -> None:
    store, _ = make_store(lambda request: httpx.Response(200, json=[row]))

    with pytest.raises(ProductEmbeddingStoreError, match="unexpected embedding row shape"):
        run(store.fetch_embedding_meta(WORKSPACE, MODEL))


@pytest.mark.parametrize("raw", ["[0.1, 0.2, 0.3]", [0.1, 0.2, 0.3]])
def test_fetch_embedding_parses_text_and_list_vectors(make_store, raw: Any) -> None:
    rows = [{"content_hash": "h1", "embedding": raw}]
    store, requests = make_store(lambda request: httpx.Response(200, json=rows))

    result = run(store.fetch_embedding(WORKSPACE, PRODUCT_A, MODEL))

    assert result == ("h1", (0.1, 0.2, 0.3))
    params = requests[0].url.params
    assert params["workspace_id"] == f"eq.{WORKSPACE}"
    assert params["product_id"] == f"eq.{PRODUCT_A}"
    assert params["embedding_model"] == f"eq.{MODEL}"
    assert params["limit"] == "1"
    assert params["select"] == "content_hash,embedding"


def test_fetch_embedding_returns_none_when_nothing_is_stored(make_store) -> None:
    store, _ = make_store(lambda request: httpx.Response(200, json=[]))

    assert run(store.fetch_embedding(WORKSPACE, PRODUCT_A, MODEL)) is None


@pytest.mark.parametrize(
    "row",
    [
        {"content_hash": "h"},
        {"embedding": "[0.1]"},
        {"content_hash": "h", "embedding": "not json"},
        {"content_hash": "h", "embedding": ["x"]},
        {"content_hash": "h", "embedding": None},
    ],
)
def test_fetch_embedding_rejects_malformed_rows(make_store, row: dict[str, Any]) -> None:
    store, _ = make_store(lambda request: httpx.Response(200, json=[row]))

    with pytest.raises(ProductEmbeddingStoreError, match="unexpected embedding row shape"):
        run(store.fetch_embedding(WORKSPACE, PRODUCT_A, MODEL))


# --------------------------------------------------------------------------
# Upserts
# --------------------------------------------------------------------------


def test_upsert_sends_expected_payload_conflict_columns_and_headers(make_store) -> None:
    store, requests = make_store(lambda request: httpx.Response(201))

    run(store.upsert_embeddings([make_record(1)]))

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert request.url.path == "/rest/v1/product_embeddings"
    assert request.url.params["on_conflict"] == "workspace_id,product_id,embedding_model"
    assert request.headers["prefer"] == "resolution=merge-duplicates,return=minimal"
    assert request.headers["apikey"] == SERVICE_KEY
    assert request.headers["authorization"] == f"Bearer {SERVICE_KEY}"

    payload = json.loads(request.content)
    assert len(payload) == 1
    updated_at = payload[0].pop("updated_at")
    assert datetime.fromisoformat(updated_at).tzinfo is not None
    assert payload[0] == {
        "workspace_id": WORKSPACE,
        "product_id": uuid_of(1),
        "embedding_model": MODEL,
        "dimension": 3,
        "content_hash": "hash-1",
        "source_text": "Product: item 1",
        "embedding": "[0.1,0.2,0.3]",
    }


def test_upsert_without_records_makes_no_request(make_store) -> None:
    store, requests = make_store(lambda request: httpx.Response(204))

    run(store.upsert_embeddings([]))

    assert requests == []


def test_upsert_splits_records_into_write_chunks(make_store) -> None:
    store, requests = make_store(lambda request: httpx.Response(204))

    run(store.upsert_embeddings([make_record(i + 1) for i in range(250)]))

    bodies = [json.loads(request.content) for request in requests]
    assert [len(body) for body in bodies] == [100, 100, 50]
    assert [row["product_id"] for body in bodies for row in body] == [
        uuid_of(i + 1) for i in range(250)
    ]


def test_partial_write_failure_reports_stored_product_ids(make_store, caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if len(handler.calls) == 1:  # type: ignore[attr-defined]
            handler.calls.append(request)  # type: ignore[attr-defined]
            return httpx.Response(500, json={"message": SECRET_BODY})
        handler.calls.append(request)  # type: ignore[attr-defined]
        return httpx.Response(204)

    handler.calls = []  # type: ignore[attr-defined]
    store, requests = make_store(handler)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingPartialWriteError) as exc_info:
        run(store.upsert_embeddings([make_record(i + 1) for i in range(250)]))

    error = exc_info.value
    assert isinstance(error, ProductEmbeddingStoreError)
    assert error.written_product_ids == tuple(uuid_of(i + 1) for i in range(100))
    assert error.total == 250
    assert str(error) == "upsert failed after 100 of 250 embeddings were stored"
    assert len(requests) == 2  # The third chunk is never sent.
    assert_no_leaks(error, caplog)


def test_partial_write_failure_on_transport_error(make_store, caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        handler.calls += 1  # type: ignore[attr-defined]
        if handler.calls == 2:  # type: ignore[attr-defined]
            raise httpx.ConnectError(f"{SECRET_BODY} refused")
        return httpx.Response(204)

    handler.calls = 0  # type: ignore[attr-defined]
    store, _ = make_store(handler)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingPartialWriteError) as exc_info:
        run(store.upsert_embeddings([make_record(i + 1) for i in range(150)]))

    assert len(exc_info.value.written_product_ids) == 100
    assert exc_info.value.total == 150
    assert_no_leaks(exc_info.value, caplog)


def test_first_chunk_failure_is_a_plain_store_error(make_store, caplog) -> None:
    store, requests = make_store(lambda request: httpx.Response(500, json={"message": SECRET_BODY}))
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(store.upsert_embeddings([make_record(i + 1) for i in range(150)]))

    assert type(exc_info.value) is ProductEmbeddingStoreError
    assert str(exc_info.value) == "request failed"
    assert len(requests) == 1
    assert_no_leaks(exc_info.value, caplog)


# --------------------------------------------------------------------------
# Error handling
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [400, 401, 404, 500, 503])
def test_http_failures_raise_generic_errors(make_store, caplog, status_code: int) -> None:
    store, _ = make_store(
        lambda request: httpx.Response(
            status_code, json={"message": SECRET_BODY, "details": SERVICE_KEY}
        )
    )
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(store.fetch_products(WORKSPACE))

    assert str(exc_info.value) == "request failed"
    assert_no_leaks(exc_info.value, caplog)
    assert f"HTTP {status_code}" in caplog.text


def test_request_failures_raise_generic_errors_without_cause(make_store, caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{SECRET_BODY} connection refused")

    store, _ = make_store(handler)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(store.fetch_embedding_meta(WORKSPACE, MODEL))

    assert str(exc_info.value) == "request failed"
    assert exc_info.value.__cause__ is None
    assert_no_leaks(exc_info.value, caplog)
    assert "ConnectError" in caplog.text


def test_unreadable_response_body(make_store, caplog) -> None:
    store, _ = make_store(
        lambda request: httpx.Response(200, content=f"not json {SECRET_BODY}".encode())
    )
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(store.fetch_products(WORKSPACE))

    assert str(exc_info.value) == "unreadable response"
    assert exc_info.value.__cause__ is None
    assert_no_leaks(exc_info.value, caplog)


@pytest.mark.parametrize("body", [{"message": SECRET_BODY}, "text", 42, None])
def test_unexpected_response_shape(make_store, caplog, body: Any) -> None:
    def handler(request):
        if body is None:
            return httpx.Response(
                200,
                content="null",
                headers={"content-type": "application/json"},
            )
        return httpx.Response(200, json=body)

    store, _ = make_store(handler)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(store.fetch_products(WORKSPACE))

    assert str(exc_info.value) == "unexpected response shape"
    assert SECRET_BODY not in str(exc_info.value)
    assert SECRET_BODY not in caplog.text


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "key"),
    [("", SERVICE_KEY), (None, SERVICE_KEY), (SUPABASE_URL, ""), (SUPABASE_URL, None)],
)
def test_missing_supabase_configuration(
    make_store, monkeypatch: pytest.MonkeyPatch, caplog, url: Any, key: Any
) -> None:
    store, requests = make_store(lambda request: httpx.Response(200, json=[]))
    monkeypatch.setattr(store_module.settings, "supabase_url", url)
    monkeypatch.setattr(store_module.settings, "supabase_service_role_key", key)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProductEmbeddingStoreError) as exc_info:
        run(store.fetch_products(WORKSPACE))
    with pytest.raises(ProductEmbeddingStoreError):
        run(store.upsert_embeddings([make_record(1)]))

    assert str(exc_info.value) == "Supabase configuration is missing"
    assert SERVICE_KEY not in str(exc_info.value)
    assert SERVICE_KEY not in caplog.text
    assert requests == []
