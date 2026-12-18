"""Tests for the product relevance API (fake Supabase, fakes for every dependency)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.analytics.embedding_support import content_hash
from app.analytics.product_embedding_ingestion import ProductEmbeddingIngestionError
from app.analytics.product_embedding_store import ProductEmbeddingStoreError
from app.analytics.product_profile import ProductProfile, prepare_product_text
from app.analytics.product_relevance import ProductRelevanceScorer
from app.api.v1 import product_relevance_routes as routes
from app.core.auth import get_current_user
from app.nlp.topic_embeddings import EmbeddingError
from app.nlp.topic_models import TopicStatus

WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
OTHER_WORKSPACE_ID = "22222222-2222-4222-8222-222222222222"
PRODUCT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
USER_ID = "33333333-3333-4333-8333-333333333333"
MODEL = "test-embedding-model"
SECRET = "SECRET-TOKEN-xyz postgres://user:pass@db.internal"
RPC_NAME = "replace_trend_product_matches"


def product_row(*, workspace_id: str = WORKSPACE_ID, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": PRODUCT_ID,
        "workspace_id": workspace_id,
        "name": "Trail Runner",
        "description": "Lightweight trail running shoes",
        "category": "footwear",
        "keywords": ["running shoes", "trail"],
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FakeQuery:
    def __init__(self, client: FakeSupabase, table: str) -> None:
        self._client = client
        self._table = table
        self._filters: list[tuple[str, Any]] = []
        self._start = 0
        self._end = 0

    def select(self, *args: Any, **kwargs: Any) -> FakeQuery:
        return self

    def eq(self, column: str, value: Any) -> FakeQuery:
        self._filters.append((column, value))
        self._client.filters.append((column, value))
        return self

    def order(self, *args: Any, **kwargs: Any) -> FakeQuery:
        return self

    def range(self, start: int, end: int) -> FakeQuery:
        self._start, self._end = start, end
        return self

    def execute(self) -> SimpleNamespace:
        if self._table == "trends" and self._client.trends_error is not None:
            raise self._client.trends_error
        rows = [
            row
            for row in self._client.tables.get(self._table, [])
            if all(str(row.get(column)) == str(value) for column, value in self._filters)
        ]
        return SimpleNamespace(data=rows[self._start : self._end + 1])


class FakeRpc:
    def __init__(self, client: FakeSupabase, params: dict[str, Any]) -> None:
        self._client = client
        self._params = params

    def execute(self) -> SimpleNamespace:
        if self._client.rpc_error is not None:
            raise self._client.rpc_error
        key = (self._params["p_workspace_id"], self._params["p_product_id"])
        self._client.stored_matches[key] = list(self._params["p_matches"])
        return SimpleNamespace(data=None)


class FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {"trends": []}
        self.filters: list[tuple[str, Any]] = []
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self.stored_matches: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.trends_error: Exception | None = None
        self.rpc_error: Exception | None = None

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)

    def rpc(self, name: str, params: dict[str, Any]) -> FakeRpc:
        self.rpc_calls.append((name, params))
        return FakeRpc(self, params)


class FakeProductStore:
    def __init__(self, products: list[dict[str, Any]]) -> None:
        self.products = products
        self.fetch_calls: list[tuple[str, tuple[str, ...]]] = []
        self.fetch_error: Exception | None = None
        self.vector: tuple[float, ...] | None = None
        self.stale = False

    async def fetch_products(
        self, workspace_id: str, product_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        self.fetch_calls.append((workspace_id, tuple(product_ids or ())))
        if self.fetch_error is not None:
            raise self.fetch_error
        return [
            dict(p)
            for p in self.products
            if str(p["workspace_id"]) == workspace_id and p["id"] in (product_ids or [])
        ]

    async def fetch_embedding(
        self, workspace_id: str, product_id: str, model: str
    ) -> tuple[str, tuple[float, ...]] | None:
        if self.vector is None:
            return None
        row = next(p for p in self.products if p["id"] == product_id)
        profile = ProductProfile.from_row(row, workspace_id=workspace_id)
        assert profile is not None
        digest = "stale" if self.stale else content_hash(prepare_product_text(profile))
        return digest, self.vector


class Env:
    """Everything a test needs to arrange and inspect."""

    def __init__(self) -> None:
        self.supabase = FakeSupabase()
        self.store = FakeProductStore([product_row()])
        self.membership = AsyncMock(return_value=True)
        self.blocked: list[str] = []
        self.rules_error: Exception | None = None
        self.rules_calls: list[str] = []
        self.ingest_calls: list[tuple[str, str]] = []
        self.ingest_error: Exception | None = None
        self.embed_calls: list[list[str]] = []
        self.embed_error: Exception | None = None
        self.theme_calls = 0
        self.theme_result: Any = None
        self.use_real_theme = False
        self.scored_keywords: list[str] = []
        self.app: FastAPI
        self.client: TestClient
        self._next_id = 0

    def add_trends(
        self, *keywords: str, workspace_id: str = WORKSPACE_ID, region: str = "IN"
    ) -> list[str]:
        """Add trend rows in the given order (newest first)."""
        ids = []
        for keyword in keywords:
            self._next_id += 1
            trend_id = str(UUID(int=self._next_id))
            ids.append(trend_id)
            self.supabase.tables["trends"].append(
                {
                    "id": trend_id,
                    "workspace_id": workspace_id,
                    "keyword": keyword,
                    "region": region,
                    "checked_at": f"2026-12-17T00:{self._next_id:02d}:00+00:00",
                    "source_status": "checked",
                }
            )
        return ids

    def post(
        self,
        body: dict[str, Any] | None = None,
        *,
        workspace_id: str = WORKSPACE_ID,
        product_id: str = PRODUCT_ID,
    ) -> Any:
        payload = {"include_theme_analysis": False} if body is None else body
        return self.client.post(
            f"/workspaces/{workspace_id}/products/{product_id}/relevance", json=payload
        )

    @property
    def persisted(self) -> dict[str, Any]:
        assert len(self.supabase.rpc_calls) == 1
        name, params = self.supabase.rpc_calls[0]
        assert name == RPC_NAME
        return params


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    env = Env()
    real_theme_analysis = routes._theme_analysis

    def load_rules(client: Any, workspace_id: UUID) -> list[str]:
        env.rules_calls.append(str(workspace_id))
        if env.rules_error is not None:
            raise env.rules_error
        return list(env.blocked)

    def evaluate(candidates: list[Any], rules: list[str]) -> list[SimpleNamespace]:
        results = []
        for candidate in candidates:
            term = next((t for t in rules if t in candidate.keyword.casefold()), None)
            results.append(
                SimpleNamespace(
                    trend_id=candidate.trend_id,
                    is_excluded=term is not None,
                    rule_type=SimpleNamespace(value="blocked_keyword"),
                    rule_value=term or "",
                    reason=f"Matches blocked term '{term}'." if term else "",
                )
            )
        return results

    class FakeIngestor:
        def __init__(self, *, store: Any) -> None:
            self.store = store

        async def ingest_product(self, workspace_id: str, product_id: str) -> None:
            env.ingest_calls.append((workspace_id, product_id))
            if env.ingest_error is not None:
                raise env.ingest_error

    async def embed_texts(
        provider: Any, texts: list[str], *, expected_model: str, expected_dimension: int
    ) -> SimpleNamespace:
        env.embed_calls.append(list(texts))
        if env.embed_error is not None:
            raise env.embed_error
        vectors = tuple(
            (1.0, 0.0, 0.0) if "running" in text.casefold() else (0.0, 1.0, 0.0) for text in texts
        )
        return SimpleNamespace(model=expected_model, vectors=vectors, dimension=3)

    async def theme_analysis(workspace_id: UUID) -> Any:
        if env.use_real_theme:
            return await real_theme_analysis(workspace_id)
        env.theme_calls += 1
        return env.theme_result

    class SpyScorer(ProductRelevanceScorer):
        def rank_trends(self, product: Any, trends: Any, *, product_embedding: Any = None) -> Any:
            env.scored_keywords.extend(trend.keyword for trend in trends)
            return super().rank_trends(product, trends, product_embedding=product_embedding)

    monkeypatch.setattr(routes, "get_supabase_client", lambda: env.supabase)
    monkeypatch.setattr(routes, "ProductEmbeddingStore", lambda: env.store)
    monkeypatch.setattr(routes, "load_brand_safety_rules", load_rules)
    monkeypatch.setattr(routes, "evaluate_brand_safety_batch", evaluate)
    monkeypatch.setattr(routes, "ProductEmbeddingIngestor", FakeIngestor)
    monkeypatch.setattr(routes, "configured_embedding_model", lambda: MODEL)
    monkeypatch.setattr(routes, "build_embedding_provider", lambda: object())
    monkeypatch.setattr(routes, "embed_texts", embed_texts)
    monkeypatch.setattr(routes, "_theme_analysis", theme_analysis)
    monkeypatch.setattr(routes, "ProductRelevanceScorer", SpyScorer)
    monkeypatch.setattr("app.core.auth.verify_workspace_membership", env.membership)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": USER_ID,
        "email": "user@example.com",
    }
    env.app = app
    env.client = TestClient(app)

    yield env

    app.dependency_overrides.clear()


def membership_workspaces(env: Env) -> set[str]:
    return {
        str(arg)
        for call in env.membership.call_args_list
        for arg in (*call.args, *call.kwargs.values())
    }


# --------------------------------------------------------------------------
# Success path
# --------------------------------------------------------------------------


def test_scores_and_ranks_trends_with_embeddings(env: Env) -> None:
    env.store.vector = (1.0, 0.0, 0.0)
    ids = env.add_trends("gardening tips", "trail running shoes")

    response = env.post()

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "workspace_id",
        "product_id",
        "embedding_status",
        "theme_analysis_status",
        "persisted_count",
        "matches",
        "excluded_trends",
        "unscored_trends",
    }
    assert body["workspace_id"] == WORKSPACE_ID
    assert body["product_id"] == PRODUCT_ID
    assert body["embedding_status"] == "ok"
    assert body["theme_analysis_status"] == "skipped"
    assert body["persisted_count"] == 2
    assert body["excluded_trends"] == []
    assert body["unscored_trends"] == []

    matches = body["matches"]
    assert [m["rank"] for m in matches] == [1, 2]
    assert [m["keyword"] for m in matches] == ["trail running shoes", "gardening tips"]
    assert [m["trend_id"] for m in matches] == [ids[1], ids[0]]
    for match in matches:
        assert set(match) == {
            "trend_id",
            "keyword",
            "rank",
            "match_score",
            "match_reason",
            "weight_coverage",
            "missing_factors",
        }
        assert 0.0 <= match["match_score"] <= 1.0
        assert match["weight_coverage"] == 55.0
        assert match["missing_factors"] == [
            "trend_momentum",
            "audience_sentiment",
            "theme_alignment",
        ]
    assert matches[0]["match_score"] > matches[1]["match_score"]
    assert env.ingest_calls == [(WORKSPACE_ID, PRODUCT_ID)]
    assert len(env.embed_calls) == 1
    assert membership_workspaces(env) >= {WORKSPACE_ID}


def test_matches_are_persisted_through_the_rpc_with_explanations(env: Env) -> None:
    env.store.vector = (1.0, 0.0, 0.0)
    env.add_trends("gardening tips", "trail running shoes")

    body = env.post().json()

    params = env.persisted
    assert set(params) == {"p_workspace_id", "p_product_id", "p_matches"}
    assert params["p_workspace_id"] == WORKSPACE_ID
    assert params["p_product_id"] == PRODUCT_ID
    assert params["p_matches"] == [
        {
            "trend_id": match["trend_id"],
            "match_score": match["match_score"],
            "match_reason": match["match_reason"],
        }
        for match in body["matches"]
    ]
    first = params["p_matches"][0]
    assert first["match_reason"].startswith("Trend 'trail running shoes' scores")
    assert "Trail Runner" in first["match_reason"]
    assert [m["match_score"] for m in params["p_matches"]] == sorted(
        (m["match_score"] for m in params["p_matches"]), reverse=True
    )


def test_only_the_latest_row_per_keyword_is_scored(env: Env) -> None:
    ids = env.add_trends("Trail Running Shoes", "trail   running shoes")

    body = env.post().json()

    assert [m["trend_id"] for m in body["matches"]] == [ids[0]]
    assert body["persisted_count"] == 1
    assert env.scored_keywords == ["Trail Running Shoes"]


def test_trends_are_loaded_across_pages(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "TRENDS_PAGE_SIZE", 2)
    env.add_trends("trail socks", "trail bag", "trail hat", "trail cap", "trail poles")

    body = env.post().json()

    assert body["persisted_count"] == 5
    assert len(body["matches"]) == 5


def test_trends_without_any_evidence_are_reported_as_unscored(env: Env) -> None:
    ids = env.add_trends("!!!", "trail running shoes")

    body = env.post().json()

    assert body["embedding_status"] == "unavailable"
    assert [m["keyword"] for m in body["matches"]] == ["trail running shoes"]
    assert body["persisted_count"] == 1
    assert len(body["unscored_trends"]) == 1
    unscored = body["unscored_trends"][0]
    assert unscored["trend_id"] == ids[0]
    assert unscored["keyword"] == "!!!"
    assert unscored["reason"].startswith("No relevance score for trend")
    assert [m["trend_id"] for m in env.persisted["p_matches"]] == [ids[1]]


# --------------------------------------------------------------------------
# Brand safety
# --------------------------------------------------------------------------


def test_brand_safety_exclusions_never_reach_scoring_embedding_or_persistence(env: Env) -> None:
    env.blocked = ["blocked"]
    env.store.vector = (1.0, 0.0, 0.0)
    ids = env.add_trends("trail running shoes", "blocked brand drop")

    body = env.post().json()

    assert body["excluded_trends"] == [
        {
            "trend_id": ids[1],
            "keyword": "blocked brand drop",
            "rule_type": "blocked_keyword",
            "rule_value": "blocked",
            "reason": "Matches blocked term 'blocked'.",
        }
    ]
    assert [m["trend_id"] for m in body["matches"]] == [ids[0]]
    assert env.scored_keywords == ["trail running shoes"]
    assert env.embed_calls == [["trail running shoes"]]
    assert [m["trend_id"] for m in env.persisted["p_matches"]] == [ids[0]]
    assert body["persisted_count"] == 1
    assert env.rules_calls == [WORKSPACE_ID]


def test_brand_safety_rules_cannot_be_sent_by_the_client(env: Env) -> None:
    env.add_trends("trail running shoes")

    response = env.post({"include_theme_analysis": False, "rules": ["x"]})

    assert response.status_code == 422
    assert env.supabase.rpc_calls == []


# --------------------------------------------------------------------------
# Empty results
# --------------------------------------------------------------------------


def test_no_trends_clears_previous_matches(env: Env) -> None:
    key = (WORKSPACE_ID, PRODUCT_ID)
    env.supabase.stored_matches[key] = [
        {"trend_id": "old", "match_score": 0.9, "match_reason": "old"}
    ]

    response = env.post({})

    assert response.status_code == 200
    body = response.json()
    assert body["matches"] == []
    assert body["excluded_trends"] == []
    assert body["unscored_trends"] == []
    assert body["persisted_count"] == 0
    assert body["embedding_status"] == "not_needed"
    assert body["theme_analysis_status"] == "skipped"
    assert env.persisted["p_matches"] == []
    assert env.supabase.stored_matches[key] == []
    assert env.ingest_calls == []
    assert env.embed_calls == []
    assert env.theme_calls == 0


def test_all_trends_excluded_clears_previous_matches(env: Env) -> None:
    env.blocked = ["blocked"]
    ids = env.add_trends("blocked one", "blocked two")
    key = (WORKSPACE_ID, PRODUCT_ID)
    env.supabase.stored_matches[key] = [
        {"trend_id": "old", "match_score": 0.9, "match_reason": "old"}
    ]

    body = env.post({}).json()

    assert body["matches"] == []
    assert {t["trend_id"] for t in body["excluded_trends"]} == set(ids)
    assert body["embedding_status"] == "not_needed"
    assert body["theme_analysis_status"] == "skipped"
    assert env.scored_keywords == []
    assert env.supabase.stored_matches[key] == []


def test_new_matches_replace_previous_ones(env: Env) -> None:
    key = (WORKSPACE_ID, PRODUCT_ID)
    env.supabase.stored_matches[key] = [
        {"trend_id": "old", "match_score": 0.9, "match_reason": "old"}
    ]
    ids = env.add_trends("trail running shoes")

    env.post()

    assert [m["trend_id"] for m in env.supabase.stored_matches[key]] == [ids[0]]


# --------------------------------------------------------------------------
# Workspace isolation and authorization
# --------------------------------------------------------------------------


def test_only_the_requested_workspace_is_read_and_written(env: Env) -> None:
    own = env.add_trends("trail running shoes")
    env.add_trends("trail running shoes foreign", workspace_id=OTHER_WORKSPACE_ID)

    body = env.post().json()

    assert [m["trend_id"] for m in body["matches"]] == own
    assert env.scored_keywords == ["trail running shoes"]
    assert ("workspace_id", WORKSPACE_ID) in env.supabase.filters
    assert ("source_status", "checked") in env.supabase.filters
    assert all(value != OTHER_WORKSPACE_ID for _, value in env.supabase.filters)
    assert env.store.fetch_calls == [(WORKSPACE_ID, (PRODUCT_ID,))]
    assert env.persisted["p_workspace_id"] == WORKSPACE_ID
    assert env.rules_calls == [WORKSPACE_ID]


def test_product_from_another_workspace_is_not_found(env: Env) -> None:
    env.store.products = [product_row(workspace_id=OTHER_WORKSPACE_ID)]
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code == 404
    assert response.json()["detail"] == "Product not found."
    assert env.store.fetch_calls == [(WORKSPACE_ID, (PRODUCT_ID,))]
    assert env.supabase.rpc_calls == []


def test_non_member_is_rejected_before_any_work(env: Env) -> None:
    def deny(*args: Any, **kwargs: Any) -> bool:
        if OTHER_WORKSPACE_ID in {str(a) for a in (*args, *kwargs.values())}:
            raise HTTPException(status_code=403, detail="Not a member of this workspace.")
        return True

    env.membership.side_effect = deny
    env.add_trends("trail running shoes")

    response = env.post(workspace_id=OTHER_WORKSPACE_ID)

    assert response.status_code == 403
    assert env.store.fetch_calls == []
    assert env.supabase.filters == []
    assert env.supabase.rpc_calls == []
    assert env.rules_calls == []


def test_unauthenticated_request_is_rejected(env: Env) -> None:
    env.app.dependency_overrides.clear()
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code in (401, 403)
    assert env.store.fetch_calls == []
    assert env.supabase.rpc_calls == []


# --------------------------------------------------------------------------
# Product errors
# --------------------------------------------------------------------------


def test_missing_product_returns_404(env: Env) -> None:
    env.store.products = []
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code == 404
    assert response.json()["detail"] == "Product not found."
    assert env.supabase.rpc_calls == []


def test_product_without_usable_profile_returns_422(env: Env) -> None:
    env.store.products = [
        product_row(name=None, description="   ", category="footwear", keywords="")
    ]
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code == 422
    assert (
        response.json()["detail"] == "Product needs a name, description or keywords to be scored."
    )
    assert env.supabase.rpc_calls == []
    assert env.rules_calls == []


def test_invalid_product_id_returns_422(env: Env) -> None:
    response = env.post(product_id="not-a-uuid")

    assert response.status_code == 422
    assert env.store.fetch_calls == []


# --------------------------------------------------------------------------
# Database failures
# --------------------------------------------------------------------------


def _fail_product_load(env: Env) -> None:
    env.store.fetch_error = ProductEmbeddingStoreError(SECRET)


def _fail_rules_runtime(env: Env) -> None:
    env.rules_error = RuntimeError(SECRET)


def _fail_rules_value(env: Env) -> None:
    env.rules_error = ValueError(SECRET)


def _fail_trends_runtime(env: Env) -> None:
    env.supabase.trends_error = RuntimeError(SECRET)


def _fail_trends_http(env: Env) -> None:
    env.supabase.trends_error = httpx.ConnectError(SECRET)


def _fail_persist(env: Env) -> None:
    env.supabase.rpc_error = RuntimeError(SECRET)


@pytest.mark.parametrize(
    ("arrange", "detail", "rpc_attempted"),
    [
        (_fail_product_load, "Product could not be loaded.", False),
        (_fail_rules_runtime, "Brand-safety settings could not be loaded.", False),
        (_fail_rules_value, "Brand-safety settings could not be loaded.", False),
        (_fail_trends_runtime, "Trend data could not be loaded.", False),
        (_fail_trends_http, "Trend data could not be loaded.", False),
        (_fail_persist, "Relevance matches could not be saved.", True),
    ],
)
def test_database_failures_return_generic_503(
    env: Env,
    caplog: pytest.LogCaptureFixture,
    arrange: Callable[[Env], None],
    detail: str,
    rpc_attempted: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    env.add_trends("trail running shoes")
    arrange(env)

    response = env.post()

    assert response.status_code == 503
    assert response.json() == {"detail": detail}
    for leaked in ("SECRET", "postgres://", "db.internal"):
        assert leaked not in response.text
        assert leaked not in caplog.text
    assert bool(env.supabase.rpc_calls) is rpc_attempted
    if not rpc_attempted:
        assert env.scored_keywords == []


# --------------------------------------------------------------------------
# Embedding failures
# --------------------------------------------------------------------------


def test_ingestion_failure_without_a_current_embedding_degrades_to_unavailable(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    env.ingest_error = ProductEmbeddingIngestionError(SECRET)
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code == 200
    body = response.json()
    assert body["embedding_status"] == "unavailable"
    assert body["persisted_count"] == 1
    assert body["matches"][0]["weight_coverage"] == 25.0
    assert "semantic_similarity" in body["matches"][0]["missing_factors"]
    assert env.embed_calls == []
    assert "SECRET" not in response.text
    assert "SECRET" not in caplog.text
    assert "ProductEmbeddingIngestionError" in caplog.text


def test_ingestion_failure_is_not_fatal_when_a_current_embedding_exists(env: Env) -> None:
    env.ingest_error = ProductEmbeddingIngestionError(SECRET)
    env.store.vector = (1.0, 0.0, 0.0)
    env.add_trends("trail running shoes")

    body = env.post().json()

    assert body["embedding_status"] == "ok"
    assert "SECRET" not in str(body)


def test_stale_product_embedding_is_not_used_as_evidence(env: Env) -> None:
    env.store.vector = (1.0, 0.0, 0.0)
    env.store.stale = True
    env.add_trends("trail running shoes")

    body = env.post().json()

    assert body["embedding_status"] == "unavailable"
    assert env.embed_calls == []
    assert body["persisted_count"] == 1


def test_trend_embedding_failure_degrades_without_leaking(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    env.store.vector = (1.0, 0.0, 0.0)
    env.embed_error = EmbeddingError(SECRET)
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code == 200
    body = response.json()
    assert body["embedding_status"] == "unavailable"
    assert body["persisted_count"] == 1
    assert "semantic_similarity" in body["matches"][0]["missing_factors"]
    assert "SECRET" not in response.text
    assert "SECRET" not in caplog.text
    assert "EmbeddingError" in caplog.text


def test_embedding_configuration_failure_degrades_to_unavailable(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    def broken_model() -> str:
        raise EmbeddingError(SECRET)

    monkeypatch.setattr(routes, "configured_embedding_model", broken_model)
    env.store.vector = (1.0, 0.0, 0.0)
    env.add_trends("trail running shoes")

    response = env.post()

    assert response.status_code == 200
    assert response.json()["embedding_status"] == "unavailable"
    assert env.embed_calls == []
    assert "SECRET" not in response.text
    assert "SECRET" not in caplog.text


# --------------------------------------------------------------------------
# Theme analysis
# --------------------------------------------------------------------------


def test_theme_analysis_is_skipped_when_not_requested(env: Env) -> None:
    env.add_trends("trail running shoes")

    body = env.post({"include_theme_analysis": False}).json()

    assert body["theme_analysis_status"] == "skipped"
    assert env.theme_calls == 0


def test_unavailable_theme_analysis_does_not_block_scoring(env: Env) -> None:
    env.theme_result = None
    env.add_trends("trail running shoes")

    response = env.post({})

    assert response.status_code == 200
    body = response.json()
    assert env.theme_calls == 1
    assert body["theme_analysis_status"] == "unavailable"
    assert body["persisted_count"] == 1
    assert len(env.persisted["p_matches"]) == 1


def test_available_theme_analysis_is_reported_ok(env: Env) -> None:
    env.theme_result = SimpleNamespace(workspace_id=WORKSPACE_ID, status=TopicStatus.OK, themes=[])
    env.add_trends("trail running shoes")

    body = env.post({}).json()

    assert body["theme_analysis_status"] == "ok"
    assert body["persisted_count"] == 1


def test_theme_service_not_configured_degrades_without_leaking(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    def unavailable_service() -> Any:
        raise HTTPException(status_code=503, detail=SECRET)

    monkeypatch.setattr(routes, "get_topic_analysis_service", unavailable_service)
    env.use_real_theme = True
    env.add_trends("trail running shoes")

    response = env.post({})

    assert response.status_code == 200
    body = response.json()
    assert body["theme_analysis_status"] == "unavailable"
    assert body["persisted_count"] == 1
    assert "SECRET" not in response.text
    assert "SECRET" not in caplog.text
    assert "HTTPException" in caplog.text


def test_theme_analysis_without_documents_is_unavailable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes, "get_topic_analysis_service", lambda: object())
    monkeypatch.setattr(routes, "load_topic_documents", lambda client, workspace_id: [])
    env.use_real_theme = True
    env.add_trends("trail running shoes")

    body = env.post({}).json()

    assert body["theme_analysis_status"] == "unavailable"
    assert body["persisted_count"] == 1
