"""Day 11 Opportunity API tests.

Exercises the real route handlers in ``app.api.v1.opportunity_routes``, the real
synchronization logic in ``app.nlp.opportunity_service`` and the real brand
profile service, against an in-memory fake Supabase client. Only the LLM
(``generate_content_drafts``) and the brand-safety settings loader are replaced.

Assumptions (details not visible in the files provided; adjust in one place):

* Fixtures live in ``<repo root>/fixtures/nlp`` (``FIXTURE_DIR``).
* ``app.core.auth.get_current_user`` / ``require_workspace`` are replaced by
  ``_install_auth``, which models bearer-token authentication (401) and
  workspace membership (403). Swap in the helper used by
  ``test_product_relevance_api.py`` if it models auth differently.
* The ``ContentDrafts`` field names used in ``opportunity_generated_drafts.json``
  (instagram: caption/hashtags, youtube: title/description, linkedin: post)
  are assumed; only the fixture needs changing if the schema differs.
* The fake RPCs model the behavior the route documents and the error codes it
  maps (P0002, 55000, 55006) for migration 0021. The SQL itself is not
  exercised here; it needs a database-level test.
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.api.v1 import opportunity_routes
from app.core.auth import get_current_user, require_workspace
from app.llm import brand_profile_service
from app.llm.schemas.content_generation import ContentDrafts, ContentGenerationRequest
from app.nlp.opportunity_service import sync_opportunities

# --------------------------------------------------------------------------
# Fixtures loading
# --------------------------------------------------------------------------

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "nlp"


def _load(name: str) -> Any:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


CATALOG = _load("opportunity_catalog.json")
MATCHES = _load("opportunity_matches.json")
SEEDS = _load("opportunity_seed.json")
DRAFT_FIXTURE = _load("opportunity_generated_drafts.json")

USER_ID = CATALOG["user"]["id"]
AUTH_HEADERS = {"Authorization": f"Bearer {CATALOG['user']['token']}"}
ALPHA = CATALOG["workspaces"]["alpha"]["id"]
BETA = CATALOG["workspaces"]["beta"]["id"]
MEMBER_WORKSPACES = {ALPHA}  # The test user belongs to ALPHA only.

PENDING_ID = SEEDS["pending"]["id"]
ACCEPTED_ID = SEEDS["accepted"]["id"]
REJECTED_ID = SEEDS["rejected"]["id"]
OTHER_WS_ID = SEEDS["other_workspace"]["id"]
UNKNOWN_ID = SEEDS["unknown_opportunity_id"]

ALPHA_INITIAL = [m for m in MATCHES["initial"] if m["workspace_id"] == ALPHA]

DECISIONS = [("accept", "accepted"), ("reject", "rejected")]
ALL_ENDPOINTS = [
    ("get", ""),
    ("post", "/{id}/accept"),
    ("post", "/{id}/reject"),
    ("post", "/{id}/generate-drafts"),
]


def url(workspace_id: str, opportunity_id: str | None = None, action: str | None = None) -> str:
    base = f"/api/v1/workspaces/{workspace_id}/opportunities"
    if opportunity_id is None:
        return base
    return f"{base}/{opportunity_id}" + (f"/{action}" if action else "")


def pair(row: dict[str, Any]) -> tuple[str, str]:
    return row["product_id"], row["trend_id"]


def match_for(rows: list[dict[str, Any]], seed: dict[str, Any]) -> dict[str, Any]:
    return next(
        r for r in rows if pair(r) == pair(seed) and r["workspace_id"] == seed["workspace_id"]
    )


# --------------------------------------------------------------------------
# Fake Supabase
# --------------------------------------------------------------------------

_BASE_TIME = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
_TABLES = (
    "workspaces",
    "products",
    "trends",
    "trend_product_matches",
    "opportunities",
    "drafts",
    "opportunity_drafts",
)


def _pg_error(code: str, message: str) -> APIError:
    return APIError({"message": message, "code": code, "hint": None, "details": None})


class _Response:
    def __init__(self, data: Any) -> None:
        self.data = data


class _Rpc:
    def __init__(self, db: FakeSupabase, name: str, params: dict[str, Any]) -> None:
        self._db, self._name, self._params = db, name, params

    def execute(self) -> _Response:
        return _Response(self._db.call_rpc(self._name, self._params))


class _Query:
    """Subset of the PostgREST query builder used by the production code."""

    def __init__(self, db: FakeSupabase, table: str) -> None:
        self._db, self._table = db, table
        self._op = "select"
        self._columns: str | None = "*"
        self._payload: Any = None
        self._on_conflict: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._orders: list[tuple[str, bool]] = []
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None

    # builder methods
    def select(self, columns: str = "*") -> _Query:
        self._columns = columns
        if self._op == "select":
            self._op = "select"
        return self

    def update(self, payload: dict[str, Any]) -> _Query:
        self._op, self._payload = "update", payload
        return self

    def upsert(self, payload: Any, on_conflict: str | None = None) -> _Query:
        self._op, self._payload, self._on_conflict = "upsert", payload, on_conflict
        return self

    def eq(self, column: str, value: Any) -> _Query:
        self._filters.append(("eq", column, value))
        return self

    def neq(self, column: str, value: Any) -> _Query:
        self._filters.append(("neq", column, value))
        return self

    def gt(self, column: str, value: Any) -> _Query:
        self._filters.append(("gt", column, value))
        return self

    def lte(self, column: str, value: Any) -> _Query:
        self._filters.append(("lte", column, value))
        return self

    def in_(self, column: str, values: list[Any]) -> _Query:
        self._filters.append(("in", column, list(values)))
        return self

    def order(self, column: str, desc: bool = False) -> _Query:
        self._orders.append((column, desc))
        return self

    def range(self, start: int, end: int) -> _Query:
        self._range = (start, end)
        return self

    def limit(self, count: int) -> _Query:
        self._limit = count
        return self

    # execution
    def execute(self) -> _Response:
        with self._db.lock:
            return _Response(getattr(self, f"_run_{self._op}")())

    def _matches(self, row: dict[str, Any]) -> bool:
        for kind, column, value in self._filters:
            actual = row.get(column)
            if kind == "eq" and str(actual) != str(value):
                return False
            if kind == "neq" and (actual is None or str(actual) == str(value)):
                return False  # SQL semantics: NULL <> x is not true.
            if kind == "gt" and (actual is None or str(actual) <= str(value)):
                return False
            if kind == "lte" and (actual is None or str(actual) > str(value)):
                return False
            if kind == "in" and str(actual) not in {str(v) for v in value}:
                return False
        return True

    def _project(self, row: dict[str, Any]) -> dict[str, Any]:
        if self._columns in (None, "*"):
            return copy.deepcopy(row)
        return {c: copy.deepcopy(row[c]) for c in self._columns.split(",") if c in row}

    def _run_select(self) -> list[dict[str, Any]]:
        rows = [r for r in self._db.tables[self._table] if self._matches(r)]
        for column, desc in reversed(self._orders):  # Stable multi-key sort.
            rows.sort(key=lambda r: (r.get(column) is None, r.get(column)), reverse=desc)
        if self._range is not None:
            rows = rows[self._range[0] : self._range[1] + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        return [self._project(r) for r in rows]

    def _run_update(self) -> list[dict[str, Any]]:
        matched = [r for r in self._db.tables[self._table] if self._matches(r)]
        for row in matched:
            row.update(copy.deepcopy(self._payload))
        self._db.writes.append(
            {
                "table": self._table,
                "op": "update",
                "payload": copy.deepcopy(self._payload),
                "matched": len(matched),
            }
        )
        return [copy.deepcopy(r) for r in matched]

    def _run_upsert(self) -> list[dict[str, Any]]:
        items = self._payload if isinstance(self._payload, list) else [self._payload]
        key_columns = (self._on_conflict or "id").split(",")
        self._db.writes.append(
            {
                "table": self._table,
                "op": "upsert",
                "payload": copy.deepcopy(items),
                "on_conflict": self._on_conflict,
            }
        )
        result = []
        for item in items:
            existing = next(
                (
                    r
                    for r in self._db.tables[self._table]
                    if all(str(r.get(c)) == str(item.get(c)) for c in key_columns)
                ),
                None,
            )
            if existing is not None:
                existing.update(copy.deepcopy(item))  # Only the payload's columns change.
                result.append(copy.deepcopy(existing))
                continue
            stamp = self._db.now().isoformat()
            row = {
                "id": self._db.new_id("31000000"),
                "status": "pending",  # Column default.
                "created_at": stamp,
                "updated_at": stamp,
            }
            row.update(copy.deepcopy(item))
            self._db.tables[self._table].append(row)
            result.append(copy.deepcopy(row))
        return result


class FakeSupabase:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tables: dict[str, list[dict[str, Any]]] = {name: [] for name in _TABLES}
        self.claims: dict[str, dict[str, Any]] = {}
        self.writes: list[dict[str, Any]] = []
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_next_persist = False
        self._clock = _BASE_TIME
        self._counters: dict[str, int] = {}

    # helpers
    def now(self) -> datetime:
        self._clock += timedelta(seconds=1)
        return self._clock

    def new_id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}-0000-4000-8000-{self._counters[prefix]:012d}"

    def table(self, name: str) -> _Query:
        return _Query(self, name)

    def rpc(self, name: str, params: dict[str, Any]) -> _Rpc:
        return _Rpc(self, name, params)

    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables[table].extend(copy.deepcopy(rows))

    def rows(self, table: str, **where: Any) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(r)
            for r in self.tables[table]
            if all(r.get(k) == v for k, v in where.items())
        ]

    def opportunity(self, opportunity_id: str) -> dict[str, Any]:
        (row,) = self.rows("opportunities", id=opportunity_id)
        return row

    def writes_for(self, table: str, op: str) -> list[dict[str, Any]]:
        return [w for w in self.writes if w["table"] == table and w["op"] == op]

    def rpc_names(self) -> list[str]:
        return [name for name, _ in self.rpc_calls]

    def linked_drafts(self, opportunity_id: str) -> list[dict[str, Any]]:
        draft_ids = {
            link["draft_id"]
            for link in self.rows("opportunity_drafts", opportunity_id=opportunity_id)
        }
        return [d for d in self.rows("drafts") if d["id"] in draft_ids]

    # RPC dispatch (models migration 0021 as documented by the route)
    def call_rpc(self, name: str, params: dict[str, Any]) -> Any:
        with self.lock:
            self.rpc_calls.append((name, copy.deepcopy(params)))
            return getattr(self, f"_rpc_{name}")(params)

    def _find_opportunity(self, params: dict[str, Any]) -> dict[str, Any]:
        row = next(
            (
                r
                for r in self.tables["opportunities"]
                if r["id"] == params["p_opportunity_id"]
                and r["workspace_id"] == params["p_workspace_id"]
            ),
            None,
        )
        if row is None:
            raise _pg_error("P0002", "opportunity not found")
        return row

    def _links(self, opportunity_id: str) -> list[dict[str, Any]]:
        return [
            link
            for link in self.tables["opportunity_drafts"]
            if link["opportunity_id"] == opportunity_id
        ]

    def _rpc_claim_opportunity_draft_generation(self, p: dict[str, Any]) -> bool:
        opportunity = self._find_opportunity(p)
        if opportunity["status"] != "accepted":
            raise _pg_error("55000", "opportunity is not accepted")
        if self._links(opportunity["id"]):
            return False
        claim = self.claims.get(opportunity["id"])
        if claim and (self._clock - claim["at"]).total_seconds() < p["p_stale_after_seconds"]:
            return False
        self.claims[opportunity["id"]] = {"token": p["p_claim_token"], "at": self.now()}
        return True

    def _rpc_release_opportunity_draft_generation(self, p: dict[str, Any]) -> None:
        claim = self.claims.get(p["p_opportunity_id"])
        if claim and claim["token"] == p["p_claim_token"]:
            del self.claims[p["p_opportunity_id"]]

    def _rpc_persist_opportunity_drafts(self, p: dict[str, Any]) -> dict[str, Any]:
        opportunity = self._find_opportunity(p)
        if opportunity["status"] != "accepted":
            raise _pg_error("55000", "opportunity is not accepted")

        links = self._links(opportunity["id"])
        if links:
            linked_ids = {link["draft_id"] for link in links}
            return {
                "created": False,
                "drafts": [d for d in self.rows("drafts") if d["id"] in linked_ids],
            }

        claim = self.claims.get(opportunity["id"])
        if claim is None or claim["token"] != p["p_claim_token"]:
            raise _pg_error("55006", "generation claim is not current")

        if self.fail_next_persist:  # Atomic: fail before anything is written.
            self.fail_next_persist = False
            raise _pg_error("XX000", "simulated persistence failure")

        created = []
        for item in p["p_drafts"]:
            stamp = self.now().isoformat()
            draft = {
                "id": self.new_id("60000000"),
                "workspace_id": opportunity["workspace_id"],
                "trend_id": opportunity["trend_id"],
                "platform": item["platform"],
                "content": item["content"],
                "status": "draft",
                "created_by": p["p_created_by"],
                "created_at": stamp,
                "updated_at": stamp,
            }
            self.tables["drafts"].append(draft)
            self.tables["opportunity_drafts"].append(
                {
                    "workspace_id": opportunity["workspace_id"],
                    "opportunity_id": opportunity["id"],
                    "draft_id": draft["id"],
                }
            )
            created.append(copy.deepcopy(draft))

        del self.claims[opportunity["id"]]
        return {"created": True, "drafts": created}


# --------------------------------------------------------------------------
# Pytest fixtures
# --------------------------------------------------------------------------


def _fake_get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if authorization != AUTH_HEADERS["Authorization"]:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return {"id": USER_ID}


def _fake_require_workspace(
    workspace_id: Any,
    user: Annotated[dict[str, Any], Depends(_fake_get_current_user)],
) -> Any:
    if str(workspace_id) not in MEMBER_WORKSPACES:
        raise HTTPException(status_code=403, detail="Not a member of this workspace")
    return workspace_id


def _install_auth(app: FastAPI) -> None:
    def require_workspace_override(
        workspace_id: UUID,
        user: Annotated[dict[str, Any], Depends(_fake_get_current_user)],
    ) -> UUID:
        return _fake_require_workspace(workspace_id, user)

    app.dependency_overrides[get_current_user] = _fake_get_current_user
    app.dependency_overrides[require_workspace] = require_workspace_override


@pytest.fixture()
def graph_starter(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    from app.agents import content_graph

    starter = AsyncMock(return_value={})
    monkeypatch.setattr(content_graph, "start_content_graph", starter)
    return starter


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch, graph_starter: AsyncMock) -> FakeSupabase:
    fake = FakeSupabase()
    fake.seed("workspaces", list(CATALOG["workspaces"].values()))
    fake.seed("products", list(CATALOG["products"].values()))
    fake.seed("trends", list(CATALOG["trends"].values()))
    monkeypatch.setattr(opportunity_routes, "get_supabase_client", lambda: fake)
    monkeypatch.setattr(
        brand_profile_service,
        "load_brand_safety_rules",
        lambda client, workspace_id: copy.deepcopy(CATALOG["brand_safety_rules"]),
    )
    return fake


@pytest.fixture()
def app(db: FakeSupabase) -> FastAPI:
    application = FastAPI()
    application.include_router(opportunity_routes.router, prefix="/api/v1")
    _install_auth(application)
    return application


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app, headers=AUTH_HEADERS)


@pytest.fixture()
def anon_client(app: FastAPI) -> TestClient:
    return TestClient(app)


@pytest.fixture()
def agent_output() -> ContentDrafts:
    return ContentDrafts.model_validate(DRAFT_FIXTURE["agent_output"])


@pytest.fixture()
def agent(monkeypatch: pytest.MonkeyPatch, agent_output: ContentDrafts) -> AsyncMock:
    mock = AsyncMock(return_value=agent_output)
    monkeypatch.setattr(opportunity_routes, "generate_content_drafts", mock)
    return mock


def seed_opportunities(db: FakeSupabase, *names: str) -> None:
    db.seed("opportunities", [SEEDS[name] for name in names])


# --------------------------------------------------------------------------
# A. Synchronization and listing
# --------------------------------------------------------------------------


class TestSynchronizationAndListing:
    def test_sync_creates_pending_opportunities_for_new_matches(self, client, db):
        db.seed("trend_product_matches", MATCHES["initial"])

        response = client.get(url(ALPHA))

        assert response.status_code == 200
        body = response.json()
        persisted = db.rows("opportunities")
        assert body["workspace_id"] == ALPHA
        assert body["total"] == len(ALPHA_INITIAL) == len(persisted)
        assert {pair(r) for r in persisted} == {pair(m) for m in ALPHA_INITIAL}
        assert all(r["workspace_id"] == ALPHA and r["status"] == "pending" for r in persisted)
        for match in ALPHA_INITIAL:
            (row,) = [r for r in persisted if pair(r) == pair(match)]
            assert row["match_score"] == pytest.approx(match["match_score"])
            assert row["match_reason"] == match["match_reason"]
        assert {o["id"] for o in body["opportunities"]} == {r["id"] for r in persisted}
        assert (
            db.writes_for("opportunities", "upsert")[0]["on_conflict"]
            == "workspace_id,product_id,trend_id"
        )

    def test_sync_refreshes_match_scores_and_reasons(self, client, db):
        seed_opportunities(db, "pending")
        db.seed("trend_product_matches", [match_for(MATCHES["refreshed"], SEEDS["pending"])])

        response = client.get(url(ALPHA))

        assert response.status_code == 200
        refreshed = match_for(MATCHES["refreshed"], SEEDS["pending"])
        row = db.opportunity(PENDING_ID)
        assert row["match_score"] == pytest.approx(refreshed["match_score"])
        assert row["match_reason"] == refreshed["match_reason"]
        assert row["status"] == "pending"
        assert row["created_at"] == SEEDS["pending"]["created_at"]
        assert row["updated_at"] != SEEDS["pending"]["updated_at"]
        (item,) = response.json()["opportunities"]
        assert item["id"] == PENDING_ID
        assert item["match_score"] == pytest.approx(refreshed["match_score"])
        assert item["match_reason"] == refreshed["match_reason"]
        assert len(db.rows("opportunities")) == 1

    def test_sync_preserves_accepted_and_rejected_decisions(self, client, db):
        seed_opportunities(db, "pending", "accepted", "rejected")
        db.seed("trend_product_matches", MATCHES["refreshed"])

        response = client.get(url(ALPHA))

        assert response.status_code == 200
        assert db.opportunity(PENDING_ID)["status"] == "pending"
        assert db.opportunity(ACCEPTED_ID)["status"] == "accepted"
        assert db.opportunity(REJECTED_ID)["status"] == "rejected"
        # Scores were refreshed even on decided rows, and no payload ever carried a status.
        for name in ("pending", "accepted", "rejected"):
            seed = SEEDS[name]
            assert db.opportunity(seed["id"])["match_score"] == pytest.approx(
                match_for(MATCHES["refreshed"], seed)["match_score"]
            )
        upserts = db.writes_for("opportunities", "upsert")
        assert upserts
        assert all("status" not in item for write in upserts for item in write["payload"])
        assert len(db.rows("opportunities")) == 3

    def test_sync_is_idempotent_and_never_creates_duplicates(self, client, db):
        db.seed("trend_product_matches", MATCHES["initial"])

        first = client.get(url(ALPHA))
        after_first = db.rows("opportunities")
        upserts_after_first = len(db.writes_for("opportunities", "upsert"))
        service_result = sync_opportunities(db, ALPHA)
        second = client.get(url(ALPHA))

        assert first.status_code == second.status_code == 200
        assert db.rows("opportunities") == after_first  # Same ids, scores and timestamps.
        assert len(after_first) == len(ALPHA_INITIAL)
        assert len(db.writes_for("opportunities", "upsert")) == upserts_after_first
        assert (service_result.matches_read, service_result.created) == (len(ALPHA_INITIAL), 0)
        assert (service_result.updated, service_result.unchanged) == (0, len(ALPHA_INITIAL))
        assert first.json()["opportunities"] == second.json()["opportunities"]

    def test_service_reports_created_then_updated_counts(self, db):
        db.seed("trend_product_matches", MATCHES["initial"])

        created = sync_opportunities(db, ALPHA)
        db.tables["trend_product_matches"] = [dict(m) for m in MATCHES["refreshed"]]
        updated = sync_opportunities(db, ALPHA)

        assert (created.created, created.updated, created.unchanged) == (3, 0, 0)
        assert (updated.created, updated.updated, updated.unchanged) == (0, 3, 0)
        assert len(db.rows("opportunities")) == 3

    def test_rejected_opportunities_are_hidden_from_listing(self, client, db):
        seed_opportunities(db, "pending", "accepted", "rejected")
        db.seed("trend_product_matches", MATCHES["initial"])

        response = client.get(url(ALPHA))

        assert REJECTED_ID not in {o["id"] for o in response.json()["opportunities"]}
        assert db.opportunity(REJECTED_ID)["status"] == "rejected"  # Hidden, not deleted.

    def test_pending_and_accepted_opportunities_remain_visible(self, client, db):
        seed_opportunities(db, "pending", "accepted", "rejected")
        db.seed("trend_product_matches", MATCHES["initial"])

        body = client.get(url(ALPHA)).json()

        statuses = {o["id"]: o["status"] for o in body["opportunities"]}
        assert statuses == {PENDING_ID: "pending", ACCEPTED_ID: "accepted"}
        assert body["total"] == 2

    def test_opportunities_of_other_workspaces_are_not_exposed_or_modified(self, client, db):
        seed_opportunities(db, "pending", "other_workspace")
        db.seed("trend_product_matches", MATCHES["refreshed"])
        other_before = db.opportunity(OTHER_WS_ID)

        body = client.get(url(ALPHA)).json()

        assert OTHER_WS_ID not in {o["id"] for o in body["opportunities"]}
        assert all(
            row["workspace_id"] == ALPHA
            for row in db.rows("opportunities")
            if row["id"] != OTHER_WS_ID
        )
        assert db.opportunity(OTHER_WS_ID) == other_before
        assert not any(
            pair(r) == pair(SEEDS["other_workspace"])
            for r in db.rows("opportunities", workspace_id=ALPHA)
        )


# --------------------------------------------------------------------------
# B. Accept / reject decisions
# --------------------------------------------------------------------------


class TestDecisions:
    @pytest.mark.parametrize(("action", "expected"), DECISIONS, ids=["accept", "reject"])
    def test_pending_opportunity_can_be_decided(self, client, db, action, expected):
        seed_opportunities(db, "pending", "accepted")
        before = db.opportunity(PENDING_ID)
        untouched = db.opportunity(ACCEPTED_ID)

        response = client.post(url(ALPHA, PENDING_ID, action))

        assert response.status_code == 200
        body = response.json()
        assert (body["id"], body["status"]) == (PENDING_ID, expected)
        assert body["match_score"] == pytest.approx(before["match_score"])
        assert datetime.fromisoformat(body["updated_at"]) > datetime.fromisoformat(
            before["updated_at"]
        )
        row = db.opportunity(PENDING_ID)
        assert row["status"] == expected
        assert {k: v for k, v in row.items() if k not in ("status", "updated_at")} == {
            k: v for k, v in before.items() if k not in ("status", "updated_at")
        }
        assert db.opportunity(ACCEPTED_ID) == untouched
        assert [(w["table"], w["op"], w["matched"]) for w in db.writes] == [
            ("opportunities", "update", 1)
        ]

    @pytest.mark.parametrize(
        ("first", "second"),
        [("accept", "accept"), ("accept", "reject"), ("reject", "accept"), ("reject", "reject")],
    )
    def test_repeated_or_conflicting_decisions_return_conflict(self, client, db, first, second):
        seed_opportunities(db, "pending")
        assert client.post(url(ALPHA, PENDING_ID, first)).status_code == 200
        decided = db.opportunity(PENDING_ID)

        response = client.post(url(ALPHA, PENDING_ID, second))

        assert response.status_code == 409
        assert response.json()["detail"] == "Opportunity has already been decided."
        assert db.opportunity(PENDING_ID) == decided  # First decision stands, untouched.

    @pytest.mark.parametrize("action", ["accept", "reject"])
    def test_already_decided_seed_rows_cannot_be_redecided(self, client, db, action):
        seed_opportunities(db, "accepted", "rejected")

        for opportunity_id in (ACCEPTED_ID, REJECTED_ID):
            assert client.post(url(ALPHA, opportunity_id, action)).status_code == 409

        assert db.opportunity(ACCEPTED_ID)["status"] == "accepted"
        assert db.opportunity(REJECTED_ID)["status"] == "rejected"

    @pytest.mark.parametrize("action", ["accept", "reject"])
    def test_nonexistent_opportunity_returns_not_found(self, client, db, action):
        seed_opportunities(db, "pending")

        response = client.post(url(ALPHA, UNKNOWN_ID, action))

        assert response.status_code == 404
        assert response.json()["detail"] == "Opportunity not found."
        assert db.opportunity(PENDING_ID)["status"] == "pending"

    @pytest.mark.parametrize("action", ["accept", "reject"])
    def test_opportunity_of_another_workspace_returns_not_found(self, client, db, action):
        seed_opportunities(db, "other_workspace")
        before = db.opportunity(OTHER_WS_ID)

        response = client.post(url(ALPHA, OTHER_WS_ID, action))

        assert response.status_code == 404
        assert response.json()["detail"] == "Opportunity not found."
        assert db.opportunity(OTHER_WS_ID) == before

    @pytest.mark.parametrize("action", ["accept", "reject"])
    def test_malformed_opportunity_id_is_rejected_by_validation(self, client, db, action):
        response = client.post(url(ALPHA, "not-a-uuid", action))

        assert response.status_code == 422
        assert db.writes == []


# --------------------------------------------------------------------------
# C. Draft generation
# --------------------------------------------------------------------------


class TestDraftGeneration:
    def test_only_accepted_opportunities_can_generate_drafts(self, client, db, agent):
        """Pending and rejected opportunities are refused (scenarios 12 and 18)."""
        seed_opportunities(db, "pending", "rejected")

        for opportunity_id in (PENDING_ID, REJECTED_ID):
            response = client.post(url(ALPHA, opportunity_id, "generate-drafts"))
            assert response.status_code == 409
            assert (
                response.json()["detail"]
                == "Opportunity must be accepted before drafts can be generated."
            )

        agent.assert_not_awaited()
        assert db.rpc_calls == []
        assert db.rows("drafts") == [] and db.rows("opportunity_drafts") == []
        assert db.opportunity(PENDING_ID)["status"] == "pending"
        assert db.opportunity(REJECTED_ID)["status"] == "rejected"

    def test_accepting_then_generating_succeeds_end_to_end(self, client, db, agent):
        seed_opportunities(db, "pending")
        assert client.post(url(ALPHA, PENDING_ID, "accept")).status_code == 200

        response = client.post(url(ALPHA, PENDING_ID, "generate-drafts"))

        assert response.status_code == 201
        agent.assert_awaited_once()

    def test_unknown_or_foreign_opportunity_cannot_generate_drafts(self, client, db, agent):
        seed_opportunities(db, "other_workspace")

        for opportunity_id in (UNKNOWN_ID, OTHER_WS_ID):
            response = client.post(url(ALPHA, opportunity_id, "generate-drafts"))
            assert response.status_code == 404
            assert response.json()["detail"] == "Opportunity not found."

        agent.assert_not_awaited()
        assert db.rpc_calls == []

    def test_generation_persists_instagram_youtube_and_linkedin_drafts(
        self, client, db, agent, agent_output, graph_starter
    ):
        seed_opportunities(db, "accepted")

        response = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        assert response.status_code == 201
        body = response.json()
        assert body["generated"] is True
        assert (body["workspace_id"], body["opportunity_id"]) == (ALPHA, ACCEPTED_ID)
        assert [d["platform"] for d in body["drafts"]] == ["instagram", "youtube", "linkedin"]
        assert body["draft_ids"] == [d["id"] for d in body["drafts"]]

        stored = {d["platform"]: d for d in db.rows("drafts")}
        assert set(stored) == {"instagram", "youtube", "linkedin"}
        assert len(db.rows("drafts")) == 3
        for platform in ("instagram", "youtube", "linkedin"):
            draft = stored[platform]
            expected_content = getattr(agent_output, platform).model_dump()
            assert json.loads(draft["content"]) == expected_content
            assert draft["workspace_id"] == ALPHA
            assert draft["trend_id"] == SEEDS["accepted"]["trend_id"]
            assert draft["created_by"] == USER_ID
            assert draft["status"] == "draft"
        response_by_platform = {d["platform"]: d for d in body["drafts"]}
        for platform, draft in stored.items():
            assert response_by_platform[platform]["id"] == draft["id"]
            assert response_by_platform[platform]["status"] == "draft"
            assert response_by_platform[platform]["content"] == json.loads(draft["content"])

        assert len(graph_starter.await_args_list) == 3
        graph_calls = {
            call.kwargs["platform"]: call.kwargs
            for call in graph_starter.await_args_list
        }
        for platform, draft in stored.items():
            graph_call = graph_calls[platform]
            assert graph_call["draft_id"] == UUID(draft["id"])
            assert graph_call["workspace_id"] == UUID(ALPHA)
            assert graph_call["seed_drafts"] == {
                platform: json.loads(draft["content"])
            }

    def test_partial_checkpoint_creation_recovers_from_saved_drafts(
        self, client, db, agent, graph_starter
    ):
        seed_opportunities(db, "accepted")
        graph_starter.side_effect = [None, RuntimeError("checkpoint unavailable"), None, None, None]

        first = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))
        assert first.status_code == 503
        assert "Drafts are saved" in first.json()["detail"]
        assert len(db.rows("drafts")) == 3
        agent.assert_awaited_once()

        retry = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))
        assert retry.status_code == 200
        assert retry.json()["generated"] is False
        assert len(retry.json()["drafts"]) == 3
        assert agent.await_count == 1
        assert len(graph_starter.await_args_list) == 5

    def test_generated_drafts_use_existing_drafts_table_shape_and_lifecycle(
        self, client, db, agent
    ):
        seed_opportunities(db, "accepted")
        preexisting = DRAFT_FIXTURE["preexisting_draft"]
        db.seed("drafts", [preexisting])
        opportunity_before = db.opportunity(ACCEPTED_ID)

        client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        columns = {
            "id",
            "workspace_id",
            "trend_id",
            "platform",
            "content",
            "status",
            "created_at",
            "updated_at",
        }
        new_drafts = [d for d in db.rows("drafts") if d["id"] != preexisting["id"]]
        assert len(new_drafts) == 3
        assert all(columns <= set(d) for d in new_drafts)
        assert all(d["status"] == "draft" for d in new_drafts)
        # Draft lifecycle untouched: unrelated draft unchanged and unlinked; opportunity unchanged.
        assert db.rows("drafts", id=preexisting["id"]) == [preexisting]
        assert preexisting["id"] not in {link["draft_id"] for link in db.rows("opportunity_drafts")}
        assert db.opportunity(ACCEPTED_ID) == opportunity_before
        assert db.writes == []  # Drafts are written only through the persistence RPC.
        assert db.rpc_names() == [
            "claim_opportunity_draft_generation",
            "persist_opportunity_drafts",
        ]

    def test_all_generated_drafts_are_linked_to_their_opportunity(self, client, db, agent):
        seed_opportunities(db, "accepted")

        body = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts")).json()

        links = db.rows("opportunity_drafts")
        assert len(links) == 3
        assert all(
            link["opportunity_id"] == ACCEPTED_ID and link["workspace_id"] == ALPHA
            for link in links
        )
        assert (
            {link["draft_id"] for link in links}
            == set(body["draft_ids"])
            == {d["id"] for d in db.rows("drafts")}
        )
        assert {d["id"] for d in db.linked_drafts(ACCEPTED_ID)} == set(body["draft_ids"])

    def test_agent_receives_request_built_from_stored_product_trend_and_brand_data(
        self, client, db, agent
    ):
        seed_opportunities(db, "accepted")
        product = CATALOG["products"]["runner"]
        trend = CATALOG["trends"]["casual_sneakers"]

        client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        request = agent.await_args.args[0]
        assert isinstance(request, ContentGenerationRequest)
        assert request.brand_profile.brand_name == CATALOG["workspaces"]["alpha"]["name"]
        assert request.brand_profile.industry == product["category"]
        assert request.brand_profile.keywords == product["keywords"]
        assert request.brand_profile.forbidden_claims == ["knockoff", "weapons", "politics"]
        assert request.brand_profile.tone == "" and request.brand_profile.target_audience == ""
        assert request.topic == f"{trend['keyword']} - {product['name']}"
        assert request.user_request == "\n".join(
            [
                f"Create content that connects the trend '{trend['keyword']}' with the product '{product['name']}'.",
                "Only make claims supported by the product details given here.",
                f"Product description: {product['description']}",
                f"Why this trend fits the product: {SEEDS['accepted']['match_reason']}",
            ]
        )
        (insight,) = request.trend_insights
        assert (insight.keyword, insight.source, insight.region) == (
            trend["keyword"],
            trend["source"],
            trend["region"],
        )
        assert insight.trend_value == trend["trend_value"] and insight.momentum == trend["momentum"]

    def test_existing_linked_drafts_are_returned_without_calling_the_agent_again(
        self, client, db, agent
    ):
        seed_opportunities(db, "accepted")
        first = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))
        tables_before = {
            name: db.rows(name) for name in ("drafts", "opportunity_drafts", "opportunities")
        }
        rpc_count = len(db.rpc_calls)

        second = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        assert (first.status_code, second.status_code) == (201, 200)
        assert second.json()["generated"] is False
        assert second.json()["draft_ids"] == first.json()["draft_ids"]
        assert second.json()["drafts"] == first.json()["drafts"]
        agent.assert_awaited_once()
        assert len(db.rpc_calls) == rpc_count  # Not even a claim is taken.
        assert {name: db.rows(name) for name in tables_before} == tables_before

    def test_concurrent_generation_requests_cannot_create_duplicate_drafts(
        self, app, db, monkeypatch, agent_output
    ):
        seed_opportunities(db, "accepted")
        path = url(ALPHA, ACCEPTED_ID, "generate-drafts")
        calls: list[ContentGenerationRequest] = []

        async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
            started, release = asyncio.Event(), asyncio.Event()

            async def slow_agent(request: ContentGenerationRequest) -> ContentDrafts:
                calls.append(request)
                started.set()
                await release.wait()
                return agent_output

            monkeypatch.setattr(opportunity_routes, "generate_content_drafts", slow_agent)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", headers=AUTH_HEADERS
            ) as ac:
                first = asyncio.create_task(ac.post(path))
                await asyncio.wait_for(started.wait(), timeout=5)
                loser = await asyncio.wait_for(ac.post(path), timeout=5)
                # While the winner is still generating: one live claim, nothing persisted.
                assert len(db.claims) == 1
                assert db.rows("drafts") == []
                release.set()
                winner = await asyncio.wait_for(first, timeout=5)
                later = await asyncio.wait_for(ac.post(path), timeout=5)
            return winner, loser, later

        winner, loser, later = asyncio.run(scenario())

        assert loser.status_code == 409
        assert (
            loser.json()["detail"]
            == "Draft generation is already in progress for this opportunity."
        )
        assert winner.status_code == 201 and winner.json()["generated"] is True
        assert later.status_code == 200 and later.json()["generated"] is False
        assert later.json()["draft_ids"] == winner.json()["draft_ids"]
        assert len(calls) == 1
        assert len(db.rows("drafts")) == 3 and len(db.rows("opportunity_drafts")) == 3
        assert sorted(d["platform"] for d in db.rows("drafts")) == [
            "instagram",
            "linkedin",
            "youtube",
        ]
        assert db.claims == {}

    def test_failed_generation_releases_claim_so_retry_succeeds(self, client, db, agent):
        seed_opportunities(db, "accepted")
        agent.side_effect = RuntimeError("provider down")

        failed = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        assert failed.status_code == 502
        assert failed.json()["detail"] == "Drafts could not be generated."
        assert db.claims == {}
        assert db.rows("drafts") == [] and db.rows("opportunity_drafts") == []
        names = db.rpc_names()
        assert names == [
            "claim_opportunity_draft_generation",
            "release_opportunity_draft_generation",
        ]
        claim_params, release_params = db.rpc_calls[0][1], db.rpc_calls[1][1]
        assert release_params["p_claim_token"] == claim_params["p_claim_token"]

        agent.side_effect = None
        retry = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        assert retry.status_code == 201 and retry.json()["generated"] is True
        assert agent.await_count == 2
        assert len(db.rows("drafts")) == 3 and len(db.rows("opportunity_drafts")) == 3
        assert db.claims == {}

    def test_failed_persistence_leaves_no_partial_state_and_allows_retry(self, client, db, agent):
        seed_opportunities(db, "accepted")
        db.fail_next_persist = True

        failed = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        assert failed.status_code == 503
        assert failed.json()["detail"] == "Drafts could not be saved."
        assert db.rows("drafts") == [] and db.rows("opportunity_drafts") == []
        assert db.claims == {}
        assert db.rpc_names()[-1] == "release_opportunity_draft_generation"

        retry = client.post(url(ALPHA, ACCEPTED_ID, "generate-drafts"))

        assert retry.status_code == 201
        assert len(db.rows("drafts")) == 3 and len(db.rows("opportunity_drafts")) == 3
        assert db.claims == {}


# --------------------------------------------------------------------------
# Authentication and workspace isolation (all endpoints)
# --------------------------------------------------------------------------


class TestAuthenticationAndIsolation:
    @pytest.mark.parametrize(("method", "suffix"), ALL_ENDPOINTS)
    def test_unauthenticated_requests_are_rejected_without_touching_data(
        self, anon_client, db, agent, method, suffix
    ):
        seed_opportunities(db, "accepted")
        db.seed("trend_product_matches", MATCHES["initial"])
        before = {name: db.rows(name) for name in _TABLES}

        response = getattr(anon_client, method)(url(ALPHA) + suffix.format(id=ACCEPTED_ID))

        assert response.status_code == 401
        assert db.writes == [] and db.rpc_calls == []
        assert {name: db.rows(name) for name in _TABLES} == before
        agent.assert_not_awaited()

    @pytest.mark.parametrize(("method", "suffix"), ALL_ENDPOINTS)
    def test_non_members_cannot_access_another_workspace(self, client, db, agent, method, suffix):
        seed_opportunities(db, "other_workspace")
        db.seed("trend_product_matches", MATCHES["initial"])
        before = {name: db.rows(name) for name in _TABLES}

        response = getattr(client, method)(url(BETA) + suffix.format(id=OTHER_WS_ID))

        assert response.status_code == 403
        assert db.writes == [] and db.rpc_calls == []
        assert {name: db.rows(name) for name in _TABLES} == before
        agent.assert_not_awaited()
