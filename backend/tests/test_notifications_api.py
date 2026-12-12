"""API tests for ``app.api.v1.notifications`` using dependency overrides and an
in-memory fake Supabase client (no network, no real Supabase, no email)."""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.api.v1 import notifications as api
from app.core.auth import get_current_user
from app.db.supabase_client import get_supabase_client

USER_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
USER_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
WORKSPACE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

NOTIFICATIONS = "notifications"
PREFERENCES = "notification_preferences"
DELIVERIES = "notification_deliveries"

BASE_TIME = datetime(2026, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# In-memory fake Supabase client
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, data: Any) -> None:
        self.data = data


class FakeQuery:
    def __init__(self, client: FakeSupabase, table: str) -> None:
        self._client = client
        self._table = table
        self._op = "select"
        self._payload: Any = None
        self._columns: list[str] | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._orders: list[tuple[str, bool]] = []
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None

    def select(self, columns: str = "*", **_kw: Any) -> FakeQuery:
        self._columns = None if columns.strip() == "*" else columns.split(",")
        return self

    def insert(self, payload: dict[str, Any], **_kw: Any) -> FakeQuery:
        self._op = "insert"
        self._payload = copy.deepcopy(payload)
        return self

    def update(self, payload: dict[str, Any], **_kw: Any) -> FakeQuery:
        self._op = "update"
        self._payload = copy.deepcopy(payload)
        return self

    def upsert(
        self, payload: dict[str, Any], on_conflict: str | None = None, **_kw: Any
    ) -> FakeQuery:
        self._op = "upsert"
        self._payload = copy.deepcopy(payload)
        self._on_conflict = on_conflict
        return self

    def eq(self, column: str, value: Any) -> FakeQuery:
        self._filters.append(("eq", column, value))
        return self

    def neq(self, column: str, value: Any) -> FakeQuery:
        self._filters.append(("neq", column, value))
        return self

    def is_(self, column: str, value: Any) -> FakeQuery:
        self._filters.append(("is", column, value))
        return self

    def order(self, column: str, desc: bool = False, **_kw: Any) -> FakeQuery:
        self._orders.append((column, desc))
        return self

    def range(self, start: int, end: int) -> FakeQuery:
        self._range = (start, end)
        return self

    def limit(self, count: int) -> FakeQuery:
        self._limit = count
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for kind, col, val in self._filters:
            if kind == "eq" and str(row.get(col)) != str(val):
                return False
            if kind == "neq" and str(row.get(col)) == str(val):
                return False
            if kind == "is":
                if str(val).lower() == "null" and row.get(col) is not None:
                    return False
                if str(val).lower() != "null" and row.get(col) is None:
                    return False
        return True

    def execute(self) -> FakeResponse:
        self._client.calls.append((self._table, self._op, list(self._filters)))
        err = self._client.errors.pop((self._table, self._op), None)
        if err is not None:
            raise err

        rows = self._client.tables.setdefault(self._table, [])

        if self._op == "select":
            matched = [r for r in rows if self._matches(r)]
            for col, desc in reversed(self._orders):
                matched.sort(key=lambda r, c=col: str(r.get(c)), reverse=desc)
            if self._range is not None:
                matched = matched[self._range[0] : self._range[1] + 1]
            if self._limit is not None:
                matched = matched[: self._limit]
            out = []
            for r in matched:
                if self._columns is not None:
                    r = {k: v for k, v in r.items() if k in self._columns}
                out.append(copy.deepcopy(r))
            return FakeResponse(out)

        if self._op == "update":
            matched = [r for r in rows if self._matches(r)]
            for r in matched:
                r.update(copy.deepcopy(self._payload))
            return FakeResponse(copy.deepcopy(matched))

        if self._op == "upsert":
            for r in rows:
                if r.get("user_id") == self._payload.get("user_id"):
                    r.update(copy.deepcopy(self._payload))
                    return FakeResponse([copy.deepcopy(r)])
            row = {"created_at": BASE_TIME.isoformat(), **copy.deepcopy(self._payload)}
            rows.append(row)
            return FakeResponse([copy.deepcopy(row)])

        if self._op == "insert":
            row = copy.deepcopy(self._payload)
            rows.append(row)
            return FakeResponse([copy.deepcopy(row)])

        raise AssertionError(f"unsupported op {self._op}")


class FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            NOTIFICATIONS: [],
            PREFERENCES: [],
            DELIVERIES: [],
        }
        self.errors: dict[tuple[str, str], Exception] = {}
        self.calls: list[tuple[str, str, list[tuple[str, str, Any]]]] = []

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)

    def fail(self, table: str, op: str, exc: Exception) -> None:
        self.errors[(table, op)] = exc


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------
@pytest.fixture
def db() -> FakeSupabase:
    return FakeSupabase()


@pytest.fixture
def current_user() -> dict[str, Any]:
    return {"id": USER_A}


@pytest.fixture
def client(db: FakeSupabase, current_user: dict[str, Any]):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_current_user] = lambda: current_user
    app.dependency_overrides[get_supabase_client] = lambda: db
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def anon_client(db: FakeSupabase):
    """App with real auth dependency semantics replaced by a 401 rejection."""
    app = FastAPI()
    app.include_router(api.router)

    def reject() -> None:
        raise HTTPException(status_code=401, detail="Not authenticated")

    app.dependency_overrides[get_current_user] = reject
    app.dependency_overrides[get_supabase_client] = lambda: db
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _notification(
    user_id: str = USER_A,
    minutes: int = 0,
    read_at: str | None = None,
    nid: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    row = {
        "id": nid or str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "user_id": user_id,
        "type": "post_published",
        "title": f"Title {minutes}",
        "body": "Body",
        "actions": [],
        "entity_type": None,
        "entity_id": None,
        "read_at": read_at,
        "created_at": (BASE_TIME + timedelta(minutes=minutes)).isoformat(),
    }
    row.update(overrides)
    return row


def _delivery(user_id: str = USER_A, minutes: int = 0, **overrides: Any) -> dict[str, Any]:
    ts = (BASE_TIME + timedelta(minutes=minutes)).isoformat()
    row = {
        "id": str(uuid.uuid4()),
        "notification_id": str(uuid.uuid4()),
        "user_id": user_id,
        "channel": "email",
        "provider": "resend",
        "status": "sent",
        "attempts": 1,
        "provider_message_id": "msg_secret_123",
        "error_code": None,
        "last_attempt_at": ts,
        "sent_at": ts,
        "created_at": ts,
        "updated_at": ts,
    }
    row.update(overrides)
    return row


def _api_error() -> APIError:
    return APIError({"message": "secret db detail", "code": "XX000", "details": "", "hint": ""})


# ---------------------------------------------------------------------------
# 1. GET /notifications
# ---------------------------------------------------------------------------
class TestListNotifications:
    def test_lists_newest_first_with_expected_fields(self, client, db):
        old = _notification(minutes=1)
        new = _notification(minutes=5)
        db.tables[NOTIFICATIONS] += [old, new]

        resp = client.get("/notifications")

        assert resp.status_code == 200
        body = resp.json()
        assert [i["id"] for i in body["items"]] == [new["id"], old["id"]]
        assert body["limit"] == 20
        assert body["offset"] == 0
        assert body["has_more"] is False
        item = body["items"][0]
        assert item["title"] == new["title"]
        assert item["workspace_id"] == WORKSPACE
        assert "user_id" not in item

    def test_empty_results(self, client):
        resp = client.get("/notifications")

        assert resp.status_code == 200
        assert resp.json() == {"items": [], "limit": 20, "offset": 0, "has_more": False}

    def test_pagination_limit_offset_and_has_more(self, client, db):
        rows = [_notification(minutes=i) for i in range(5)]
        db.tables[NOTIFICATIONS] += rows
        newest_first = [r["id"] for r in sorted(rows, key=lambda r: r["created_at"], reverse=True)]

        page1 = client.get("/notifications", params={"limit": 2, "offset": 0}).json()
        page2 = client.get("/notifications", params={"limit": 2, "offset": 2}).json()
        page3 = client.get("/notifications", params={"limit": 2, "offset": 4}).json()

        assert [i["id"] for i in page1["items"]] == newest_first[0:2]
        assert page1["has_more"] is True
        assert [i["id"] for i in page2["items"]] == newest_first[2:4]
        assert page2["has_more"] is True
        assert [i["id"] for i in page3["items"]] == newest_first[4:5]
        assert page3["has_more"] is False
        assert page2["limit"] == 2 and page2["offset"] == 2

    def test_exact_page_boundary_has_no_more(self, client, db):
        db.tables[NOTIFICATIONS] += [_notification(minutes=i) for i in range(2)]

        body = client.get("/notifications", params={"limit": 2}).json()

        assert len(body["items"]) == 2
        assert body["has_more"] is False

    def test_only_current_users_notifications_are_returned(self, client, db):
        mine = _notification(USER_A)
        theirs = _notification(USER_B)
        db.tables[NOTIFICATIONS] += [mine, theirs]

        body = client.get("/notifications").json()

        assert [i["id"] for i in body["items"]] == [mine["id"]]
        assert theirs["id"] not in client.get("/notifications").text

    def test_user_id_query_parameter_is_ignored(self, client, db):
        db.tables[NOTIFICATIONS] += [_notification(USER_A), _notification(USER_B)]

        body = client.get("/notifications", params={"user_id": USER_B}).json()

        assert len(body["items"]) == 1
        assert all(c[2] and ("eq", "user_id", USER_A) in c[2] for c in db.calls if c[1] == "select")

    @pytest.mark.parametrize(
        "params",
        [
            {"limit": 0},
            {"limit": 101},
            {"limit": -1},
            {"offset": -1},
            {"limit": "abc"},
            {"offset": "x"},
        ],
    )
    def test_invalid_pagination_is_rejected(self, client, params):
        assert client.get("/notifications", params=params).status_code == 422

    def test_database_failure_returns_generic_503(self, client, db):
        db.fail(NOTIFICATIONS, "select", _api_error())

        resp = client.get("/notifications")

        assert resp.status_code == 503
        assert "secret" not in resp.text


# ---------------------------------------------------------------------------
# 2. PATCH /notifications/{id}/read
# ---------------------------------------------------------------------------
class TestMarkRead:
    def test_marks_unread_notification_as_read(self, client, db):
        row = _notification()
        db.tables[NOTIFICATIONS].append(row)

        resp = client.patch(f"/notifications/{row['id']}/read")

        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == row["id"]
        assert body["read_at"] is not None
        read_at = datetime.fromisoformat(body["read_at"])
        assert read_at.tzinfo is not None
        assert abs(datetime.now(UTC) - read_at) < timedelta(minutes=1)
        assert db.tables[NOTIFICATIONS][0]["read_at"] is not None

    def test_update_is_filtered_by_id_and_user(self, client, db):
        row = _notification()
        db.tables[NOTIFICATIONS].append(row)

        client.patch(f"/notifications/{row['id']}/read")

        updates = [c for c in db.calls if c[1] == "update"]
        assert len(updates) == 1
        filters = updates[0][2]
        assert ("eq", "id", row["id"]) in filters
        assert ("eq", "user_id", USER_A) in filters

    def test_already_read_keeps_original_timestamp(self, client, db):
        original = (BASE_TIME + timedelta(hours=1)).isoformat()
        row = _notification(read_at=original)
        db.tables[NOTIFICATIONS].append(row)

        resp = client.patch(f"/notifications/{row['id']}/read")

        assert resp.status_code == 200
        assert db.tables[NOTIFICATIONS][0]["read_at"] == original
        assert not [c for c in db.calls if c[1] == "update"]
        returned = datetime.fromisoformat(resp.json()["read_at"])
        assert returned == datetime.fromisoformat(original)

    def test_missing_notification_returns_404(self, client):
        resp = client.patch(f"/notifications/{uuid.uuid4()}/read")

        assert resp.status_code == 404
        assert resp.json()["detail"] == "Notification not found"

    def test_other_users_notification_returns_404_and_is_untouched(self, client, db):
        row = _notification(USER_B)
        db.tables[NOTIFICATIONS].append(row)

        resp = client.patch(f"/notifications/{row['id']}/read")

        assert resp.status_code == 404
        assert db.tables[NOTIFICATIONS][0]["read_at"] is None
        assert not [c for c in db.calls if c[1] == "update"]

    def test_other_user_and_missing_are_indistinguishable(self, client, db):
        row = _notification(USER_B)
        db.tables[NOTIFICATIONS].append(row)

        other = client.patch(f"/notifications/{row['id']}/read")
        missing = client.patch(f"/notifications/{uuid.uuid4()}/read")

        assert other.status_code == missing.status_code == 404
        assert other.json() == missing.json()

    def test_invalid_uuid_is_rejected(self, client):
        assert client.patch("/notifications/not-a-uuid/read").status_code == 422

    def test_lost_race_returns_current_row(self, client, db):
        """Update matches nothing (another request marked it read first)."""
        row = _notification()
        db.tables[NOTIFICATIONS].append(row)
        concurrent = (BASE_TIME + timedelta(hours=2)).isoformat()

        original_execute = FakeQuery.execute
        state = {"n": 0}

        def racing_execute(self: FakeQuery) -> FakeResponse:
            if self._op == "update" and state["n"] == 0:
                state["n"] += 1
                db.tables[NOTIFICATIONS][0]["read_at"] = concurrent
            return original_execute(self)

        FakeQuery.execute = racing_execute  # type: ignore[method-assign]
        try:
            resp = client.patch(f"/notifications/{row['id']}/read")
        finally:
            FakeQuery.execute = original_execute  # type: ignore[method-assign]

        assert resp.status_code == 200
        assert db.tables[NOTIFICATIONS][0]["read_at"] == concurrent

    def test_database_failure_returns_generic_503(self, client, db):
        row = _notification()
        db.tables[NOTIFICATIONS].append(row)
        db.fail(NOTIFICATIONS, "update", _api_error())

        resp = client.patch(f"/notifications/{row['id']}/read")

        assert resp.status_code == 503
        assert "secret" not in resp.text
        assert db.tables[NOTIFICATIONS][0]["read_at"] is None

    def test_lookup_failure_returns_generic_503(self, client, db):
        db.fail(NOTIFICATIONS, "select", RuntimeError("secret boom"))

        resp = client.patch(f"/notifications/{uuid.uuid4()}/read")

        assert resp.status_code == 503
        assert "secret" not in resp.text


# ---------------------------------------------------------------------------
# 3. Preferences
# ---------------------------------------------------------------------------
class TestPreferences:
    def test_defaults_when_no_row_exists(self, client, db):
        resp = client.get("/notifications/preferences")

        assert resp.status_code == 200
        body = resp.json()
        assert body["in_app_enabled"] is True
        assert body["email_enabled"] is True
        assert body["created_at"] is None
        assert body["updated_at"] is None
        assert db.tables[PREFERENCES] == []

    def test_retrieves_stored_preferences(self, client, db):
        db.tables[PREFERENCES].append(
            {
                "user_id": USER_A,
                "in_app_enabled": False,
                "email_enabled": True,
                "created_at": BASE_TIME.isoformat(),
                "updated_at": BASE_TIME.isoformat(),
            }
        )

        body = client.get("/notifications/preferences").json()

        assert body["in_app_enabled"] is False
        assert body["email_enabled"] is True
        assert "user_id" not in body

    def test_other_users_preferences_are_not_returned(self, client, db):
        db.tables[PREFERENCES].append(
            {
                "user_id": USER_B,
                "in_app_enabled": False,
                "email_enabled": False,
                "created_at": BASE_TIME.isoformat(),
                "updated_at": BASE_TIME.isoformat(),
            }
        )

        body = client.get("/notifications/preferences").json()

        assert body["in_app_enabled"] is True
        assert body["email_enabled"] is True

    def test_put_updates_and_returns_preferences(self, client, db):
        resp = client.put(
            "/notifications/preferences",
            json={"in_app_enabled": False, "email_enabled": True},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["in_app_enabled"] is False
        assert body["email_enabled"] is True
        assert body["updated_at"] is not None
        assert len(db.tables[PREFERENCES]) == 1
        assert db.tables[PREFERENCES][0]["user_id"] == USER_A

        again = client.put(
            "/notifications/preferences",
            json={"in_app_enabled": True, "email_enabled": False},
        )
        assert again.status_code == 200
        assert len(db.tables[PREFERENCES]) == 1
        assert client.get("/notifications/preferences").json()["email_enabled"] is False

    def test_put_cannot_target_another_user(self, client, db):
        resp = client.put(
            "/notifications/preferences",
            json={"in_app_enabled": False, "email_enabled": False, "user_id": USER_B},
        )

        assert resp.status_code == 422
        assert db.tables[PREFERENCES] == []

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"in_app_enabled": True},
            {"email_enabled": True},
            {"in_app_enabled": "true", "email_enabled": True},
            {"in_app_enabled": 1, "email_enabled": True},
            {"in_app_enabled": True, "email_enabled": "yes"},
            {"in_app_enabled": None, "email_enabled": True},
            {"in_app_enabled": True, "email_enabled": True, "extra": 1},
            {"in_app_enabled": True, "email_enabled": True, "user_id": USER_B},
        ],
    )
    def test_put_rejects_invalid_payloads(self, client, db, payload):
        resp = client.put("/notifications/preferences", json=payload)

        assert resp.status_code == 422
        assert db.tables[PREFERENCES] == []

    def test_put_rejects_non_json_body(self, client):
        resp = client.put(
            "/notifications/preferences",
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 422

    def test_get_database_failure_returns_generic_503(self, client, db):
        db.fail(PREFERENCES, "select", _api_error())

        resp = client.get("/notifications/preferences")

        assert resp.status_code == 503
        assert "secret" not in resp.text

    def test_put_database_failure_returns_generic_503(self, client, db):
        db.fail(PREFERENCES, "upsert", _api_error())

        resp = client.put(
            "/notifications/preferences",
            json={"in_app_enabled": True, "email_enabled": True},
        )

        assert resp.status_code == 503
        assert "secret" not in resp.text


# ---------------------------------------------------------------------------
# 4. GET /notifications/deliveries
# ---------------------------------------------------------------------------
class TestListDeliveries:
    def test_lists_safe_delivery_metadata_newest_first(self, client, db):
        old = _delivery(minutes=1)
        new = _delivery(minutes=9, status="failed", error_code="http_422", sent_at=None)
        db.tables[DELIVERIES] += [old, new]

        resp = client.get("/notifications/deliveries")

        assert resp.status_code == 200
        body = resp.json()
        assert [i["id"] for i in body["items"]] == [new["id"], old["id"]]
        assert body["limit"] == 20 and body["offset"] == 0
        assert body["has_more"] is False
        first = body["items"][0]
        assert first["status"] == "failed"
        assert first["error_code"] == "http_422"
        assert first["channel"] == "email"
        assert first["provider"] == "resend"

    def test_response_never_exposes_sensitive_fields(self, client, db):
        db.tables[DELIVERIES].append(_delivery())

        resp = client.get("/notifications/deliveries")

        item = resp.json()["items"][0]
        assert "user_id" not in item
        assert "provider_message_id" not in item
        assert "msg_secret_123" not in resp.text

    def test_only_current_users_deliveries_are_returned(self, client, db):
        mine = _delivery(USER_A)
        theirs = _delivery(USER_B)
        db.tables[DELIVERIES] += [mine, theirs]

        resp = client.get("/notifications/deliveries")

        assert [i["id"] for i in resp.json()["items"]] == [mine["id"]]
        assert theirs["id"] not in resp.text

    def test_empty_results(self, client):
        body = client.get("/notifications/deliveries").json()

        assert body == {"items": [], "limit": 20, "offset": 0, "has_more": False}

    def test_pagination(self, client, db):
        db.tables[DELIVERIES] += [_delivery(minutes=i) for i in range(3)]

        page1 = client.get("/notifications/deliveries", params={"limit": 2}).json()
        page2 = client.get("/notifications/deliveries", params={"limit": 2, "offset": 2}).json()

        assert len(page1["items"]) == 2 and page1["has_more"] is True
        assert len(page2["items"]) == 1 and page2["has_more"] is False

    def test_invalid_pagination_is_rejected(self, client):
        assert client.get("/notifications/deliveries", params={"limit": 0}).status_code == 422
        assert client.get("/notifications/deliveries", params={"offset": -1}).status_code == 422

    def test_database_failure_returns_generic_503(self, client, db):
        db.fail(DELIVERIES, "select", _api_error())

        resp = client.get("/notifications/deliveries")

        assert resp.status_code == 503
        assert "secret" not in resp.text


# ---------------------------------------------------------------------------
# 5. Unauthenticated requests
# ---------------------------------------------------------------------------
class TestUnauthenticated:
    @pytest.mark.parametrize(
        "method,path,json_body",
        [
            ("GET", "/notifications", None),
            ("PATCH", f"/notifications/{uuid.uuid4()}/read", None),
            ("GET", "/notifications/preferences", None),
            ("PUT", "/notifications/preferences", {"in_app_enabled": True, "email_enabled": True}),
            ("GET", "/notifications/deliveries", None),
        ],
    )
    def test_requests_without_auth_are_rejected(self, anon_client, db, method, path, json_body):
        resp = anon_client.request(method, path, json=json_body)

        assert resp.status_code == 401
        assert db.calls == []

    def test_unoverridden_auth_dependency_rejects_requests(self, db):
        """Without overriding get_current_user, a request lacking credentials fails."""
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[get_supabase_client] = lambda: db
        with TestClient(app, raise_server_exceptions=False) as c:
            resp = c.get("/notifications")

        assert resp.status_code in (401, 403)
        assert db.calls == []

    def test_user_without_id_is_rejected(self, db):
        app = FastAPI()
        app.include_router(api.router)

        def missing_user() -> dict[str, Any]:
            return {}

        app.dependency_overrides[get_current_user] = missing_user
        app.dependency_overrides[get_supabase_client] = lambda: db
        with TestClient(app, raise_server_exceptions=False) as c:
            resp = c.get("/notifications")

        assert resp.status_code == 401
        assert db.calls == []


# ---------------------------------------------------------------------------
# 6. Service / database failure mapping
# ---------------------------------------------------------------------------
class TestErrorMapping:
    @pytest.mark.parametrize(
        "exc",
        [RuntimeError("secret boom"), _api_error()],
    )
    def test_expected_database_errors_map_to_503(self, client, db, exc):
        db.fail(NOTIFICATIONS, "select", exc)

        resp = client.get("/notifications")

        assert resp.status_code == 503
        assert resp.json() == {"detail": "Notification service is temporarily unavailable"}

    def test_httpx_error_maps_to_503(self, client, db):
        import httpx

        db.fail(DELIVERIES, "select", httpx.ConnectError("secret network detail"))

        resp = client.get("/notifications/deliveries")

        assert resp.status_code == 503
        assert "secret" not in resp.text

    def test_service_validation_error_maps_to_400(self, client, monkeypatch):
        from app.services.notifications import NotificationValidationError

        def boom(*_a: Any, **_k: Any) -> None:
            raise NotificationValidationError("secret validation detail")

        monkeypatch.setattr(api, "get_notification_preferences", boom)

        resp = client.get("/notifications/preferences")

        assert resp.status_code == 400
        assert resp.json() == {"detail": "Invalid request"}
        assert "secret" not in resp.text

    def test_service_database_error_maps_to_503(self, client, monkeypatch):
        from app.services.notifications import NotificationDatabaseError

        def boom(*_a: Any, **_k: Any) -> None:
            raise NotificationDatabaseError("secret db detail")

        monkeypatch.setattr(api, "update_notification_preferences", boom)

        resp = client.put(
            "/notifications/preferences",
            json={"in_app_enabled": True, "email_enabled": True},
        )

        assert resp.status_code == 503
        assert "secret" not in resp.text

    def test_errors_do_not_log_exception_messages(self, client, db, caplog):
        caplog.set_level("DEBUG")
        db.fail(NOTIFICATIONS, "select", RuntimeError("secret boom"))

        client.get("/notifications")

        assert "secret boom" not in caplog.text
        assert "RuntimeError" in caplog.text
