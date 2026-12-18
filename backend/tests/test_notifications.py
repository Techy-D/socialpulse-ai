"""Tests for ``app.services.notifications`` using an in-memory fake Supabase client."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from app.services import notifications as svc
from app.services.notifications import (
    NotificationConflictError,
    NotificationDatabaseError,
    NotificationNotFoundError,
    NotificationValidationError,
)

PREFERENCES = "notification_preferences"
NOTIFICATIONS = "notifications"
DELIVERIES = "notification_deliveries"

OLD_TS = "2000-01-01T00:00:00+00:00"


# ---------------------------------------------------------------------------
# In-memory fake Supabase client
# ---------------------------------------------------------------------------
class FakeAPIError(Exception):
    """Simulates a postgrest error carrying a PostgreSQL SQLSTATE code."""

    def __init__(self, code: str, message: str = "simulated database error") -> None:
        super().__init__(message)
        self.code = code


class FakeResponse:
    def __init__(self, data: Any) -> None:
        self.data = data


_UNIQUE_KEYS: dict[str, tuple[str, ...]] = {
    PREFERENCES: ("user_id",),
    NOTIFICATIONS: ("id",),
    DELIVERIES: ("notification_id", "channel"),
}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _defaults_for(table: str) -> dict[str, Any]:
    if table == PREFERENCES:
        return {"created_at": _utc_now(), "updated_at": _utc_now()}
    if table == NOTIFICATIONS:
        return {
            "id": str(uuid.uuid4()),
            "read_at": None,
            "created_at": _utc_now(),
        }
    if table == DELIVERIES:
        return {
            "id": str(uuid.uuid4()),
            "provider_message_id": None,
            "error_code": None,
            "last_attempt_at": None,
            "sent_at": None,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
    return {"id": str(uuid.uuid4())}


class FakeQuery:
    def __init__(self, client: FakeSupabaseClient, table: str) -> None:
        self._client = client
        self._table = table
        self._op = "select"
        self._payload: Any = None
        self._on_conflict: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._limit: int | None = None
        self.returning: Any = None

    # -- builders -----------------------------------------------------------
    def select(self, *_args: Any, **_kwargs: Any) -> FakeQuery:
        self._op = "select"
        return self

    def insert(self, payload: dict[str, Any], **_kwargs: Any) -> FakeQuery:
        self._op = "insert"
        self._payload = copy.deepcopy(payload)
        return self

    def update(self, payload: dict[str, Any], returning: Any = None, **_kwargs: Any) -> FakeQuery:
        self._op = "update"
        self._payload = copy.deepcopy(payload)
        self.returning = returning
        self._client.last_update_returning = returning
        return self

    def upsert(
        self, payload: dict[str, Any], on_conflict: str | None = None, **_kwargs: Any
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

    def limit(self, count: int) -> FakeQuery:
        self._limit = count
        return self

    # -- execution ----------------------------------------------------------
    def _matches(self, row: dict[str, Any]) -> bool:
        for kind, column, value in self._filters:
            if kind == "eq" and row.get(column) != value:
                return False
            if kind == "neq" and row.get(column) == value:
                return False
        return True

    def execute(self) -> FakeResponse:
        key = (self._table, self._op)

        for hook in self._client.hooks.pop(key, []):
            hook(self._client)

        queued = self._client.errors.get(key)
        if queued:
            raise queued.pop(0)

        self._client.calls.append(key)
        rows = self._client.tables.setdefault(self._table, [])

        if self._op == "select":
            matched = [r for r in rows if self._matches(r)]
            if self._limit is not None:
                matched = matched[: self._limit]
            return FakeResponse(copy.deepcopy(matched))

        if self._op == "insert":
            return FakeResponse([self._insert_row(rows, self._payload)])

        if self._op == "update":
            matched = [r for r in rows if self._matches(r)]
            for row in matched:
                row.update(copy.deepcopy(self._payload))
            return FakeResponse(copy.deepcopy(matched))

        if self._op == "upsert":
            conflict_col = self._on_conflict or _UNIQUE_KEYS[self._table][0]
            for row in rows:
                if row.get(conflict_col) == self._payload.get(conflict_col):
                    row.update(copy.deepcopy(self._payload))
                    return FakeResponse([copy.deepcopy(row)])
            return FakeResponse([self._insert_row(rows, self._payload)])

        raise AssertionError(f"Unsupported operation: {self._op}")

    def _insert_row(self, rows: list[dict[str, Any]], payload: dict[str, Any]) -> dict[str, Any]:
        unique_cols = _UNIQUE_KEYS.get(self._table, ())
        if unique_cols and "id" not in unique_cols or unique_cols == ("id",):
            pass
        for existing in rows:
            if unique_cols and all(
                col in payload and existing.get(col) == payload[col] for col in unique_cols
            ):
                raise FakeAPIError("23505", "duplicate key value")

            if self._table == NOTIFICATIONS and payload.get("dedupe_key") is not None:
                dedupe_columns = ("workspace_id", "user_id", "dedupe_key")
                if all(existing.get(column) == payload.get(column) for column in dedupe_columns):
                    raise FakeAPIError("23505", "duplicate notification dedupe key")
        row = {**_defaults_for(self._table), **copy.deepcopy(payload)}
        rows.append(row)
        return copy.deepcopy(row)


class FakeSupabaseClient:
    """Minimal in-memory stand-in supporting the chains used by the service."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            PREFERENCES: [],
            NOTIFICATIONS: [],
            DELIVERIES: [],
        }
        self.errors: dict[tuple[str, str], list[Exception]] = {}
        self.hooks: dict[tuple[str, str], list[Callable[[FakeSupabaseClient], None]]] = {}
        self.calls: list[tuple[str, str]] = []
        self.last_update_returning: Any = None

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)

    # -- test helpers -------------------------------------------------------
    def fail_next(self, table: str, op: str, exc: Exception) -> None:
        self.errors.setdefault((table, op), []).append(exc)

    def before_next(self, table: str, op: str, hook: Callable[[FakeSupabaseClient], None]) -> None:
        self.hooks.setdefault((table, op), []).append(hook)

    def count(self, table: str) -> int:
        return len(self.tables[table])

    def call_count(self, table: str, op: str) -> int:
        return self.calls.count((table, op))


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------
@pytest.fixture
def client() -> FakeSupabaseClient:
    return FakeSupabaseClient()


@pytest.fixture
def ids() -> dict[str, str]:
    return {
        "workspace": str(uuid.uuid4()),
        "user": str(uuid.uuid4()),
        "other_user": str(uuid.uuid4()),
        "notification": str(uuid.uuid4()),
    }


def _notification_kwargs(ids: dict[str, str], **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "workspace_id": ids["workspace"],
        "user_id": ids["user"],
        "type": "post_published",
        "title": "Post published",
    }
    kwargs.update(overrides)
    return kwargs


def _make_delivery(client: FakeSupabaseClient, ids: dict[str, str]) -> dict[str, Any]:
    delivery = svc.create_email_delivery(client, ids["notification"], ids["user"])
    # Backdate timestamps so later updates are observably newer.
    row = client.tables[DELIVERIES][0]
    row["created_at"] = OLD_TS
    row["updated_at"] = OLD_TS
    return delivery


def _stored_delivery(client: FakeSupabaseClient) -> dict[str, Any]:
    return client.tables[DELIVERIES][0]


# ---------------------------------------------------------------------------
# 1 & 2. Preferences
# ---------------------------------------------------------------------------
class TestPreferences:
    def test_defaults_returned_when_no_row_exists(self, client, ids):
        prefs = svc.get_notification_preferences(client, ids["user"])

        assert prefs["user_id"] == ids["user"]
        assert prefs["in_app_enabled"] is True
        assert prefs["email_enabled"] is True
        assert client.count(PREFERENCES) == 0  # defaults are not persisted

    def test_defaults_accept_uuid_user_id(self, client):
        uid = uuid.uuid4()
        prefs = svc.get_notification_preferences(client, uid)
        assert prefs["user_id"] == str(uid)

    def test_stored_preferences_are_returned(self, client, ids):
        client.tables[PREFERENCES].append(
            {
                "user_id": ids["user"],
                "in_app_enabled": False,
                "email_enabled": True,
                "created_at": OLD_TS,
                "updated_at": OLD_TS,
            }
        )

        prefs = svc.get_notification_preferences(client, ids["user"])

        assert prefs["in_app_enabled"] is False
        assert prefs["email_enabled"] is True

    def test_update_creates_then_updates_single_row(self, client, ids):
        first = svc.update_notification_preferences(
            client, ids["user"], in_app_enabled=True, email_enabled=False
        )
        assert first["user_id"] == ids["user"]
        assert first["in_app_enabled"] is True
        assert first["email_enabled"] is False
        assert client.count(PREFERENCES) == 1
        datetime.fromisoformat(first["updated_at"])  # valid ISO timestamp

        second = svc.update_notification_preferences(
            client, ids["user"], in_app_enabled=False, email_enabled=True
        )
        assert second["in_app_enabled"] is False
        assert second["email_enabled"] is True
        assert second["created_at"] == first["created_at"]
        assert client.count(PREFERENCES) == 1

        fetched = svc.get_notification_preferences(client, ids["user"])
        assert fetched["in_app_enabled"] is False
        assert fetched["email_enabled"] is True

    def test_update_isolated_per_user(self, client, ids):
        svc.update_notification_preferences(client, ids["user"], False, False)
        other = svc.get_notification_preferences(client, ids["other_user"])
        assert other["in_app_enabled"] is True
        assert other["email_enabled"] is True

    @pytest.mark.parametrize("bad", ["yes", 1, None])
    def test_update_rejects_non_boolean_values(self, client, ids, bad):
        with pytest.raises(NotificationValidationError):
            svc.update_notification_preferences(client, ids["user"], bad, True)
        with pytest.raises(NotificationValidationError):
            svc.update_notification_preferences(client, ids["user"], True, bad)
        assert client.count(PREFERENCES) == 0

    def test_database_errors_are_wrapped(self, client, ids):
        client.fail_next(PREFERENCES, "select", FakeAPIError("XX000"))
        with pytest.raises(NotificationDatabaseError):
            svc.get_notification_preferences(client, ids["user"])

        client.fail_next(PREFERENCES, "upsert", FakeAPIError("XX000"))
        with pytest.raises(NotificationDatabaseError):
            svc.update_notification_preferences(client, ids["user"], True, True)


# ---------------------------------------------------------------------------
# 3 & 4. Notification creation
# ---------------------------------------------------------------------------
class TestCreateNotification:
    def test_persists_all_fields(self, client, ids):
        entity_id = str(uuid.uuid4())
        actions = [{"label": "View", "url": "/posts/1"}]

        row = svc.create_notification(
            client,
            ids["workspace"],
            ids["user"],
            "post_published",
            "Post published",
            body="Your post is live",
            actions=actions,
            entity_type="post",
            entity_id=entity_id,
        )

        assert row["id"]
        assert row["workspace_id"] == ids["workspace"]
        assert row["user_id"] == ids["user"]
        assert row["type"] == "post_published"
        assert row["title"] == "Post published"
        assert row["body"] == "Your post is live"
        assert row["actions"] == actions
        assert row["entity_type"] == "post"
        assert row["entity_id"] == entity_id
        assert client.count(NOTIFICATIONS) == 1
        assert client.tables[NOTIFICATIONS][0]["id"] == row["id"]

    def test_actions_default_to_empty_list(self, client, ids):
        row = svc.create_notification(client, ids["workspace"], ids["user"], "info", "Hello")

        assert row["actions"] == []
        assert row["body"] is None
        assert row["entity_type"] is None
        assert row["entity_id"] is None

    def test_uuid_identifiers_are_stringified(self, client):
        wid, uid, eid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

        row = svc.create_notification(client, wid, uid, "info", "Hello", entity_id=eid)

        assert row["workspace_id"] == str(wid)
        assert row["user_id"] == str(uid)
        assert row["entity_id"] == str(eid)

    def test_actions_are_copied_not_aliased(self, client, ids):
        actions = [{"label": "View"}]
        svc.create_notification(
            client, ids["workspace"], ids["user"], "info", "Hello", actions=actions
        )
        actions[0]["label"] = "mutated"
        assert client.tables[NOTIFICATIONS][0]["actions"] == [{"label": "View"}]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"workspace_id": ""},
            {"workspace_id": "   "},
            {"workspace_id": None},
            {"user_id": ""},
            {"user_id": None},
            {"type": ""},
            {"type": "   "},
            {"type": None},
            {"title": ""},
            {"title": "   "},
            {"title": None},
            {"body": 123},
            {"body": ["not", "a", "string"]},
            {"entity_type": 5},
            {"entity_type": {"a": 1}},
            {"actions": "not-a-list"},
            {"actions": {"label": "x"}},
            {"actions": [1, 2]},
            {"actions": [{"ok": True}, "bad"]},
            {"entity_id": ""},
            {"entity_id": "   "},
            {"entity_id": 123},
        ],
    )
    def test_invalid_inputs_are_rejected(self, client, ids, overrides):
        with pytest.raises(NotificationValidationError):
            svc.create_notification(client, **_notification_kwargs(ids, **overrides))
        assert client.count(NOTIFICATIONS) == 0

    def test_dedupe_key_is_persisted_when_provided(self, client, ids):
        row = svc.create_notification(
            client,
            **_notification_kwargs(ids),
            dedupe_key="negative-sentiment:2026-12-18T15",
        )

        assert row["dedupe_key"] == "negative-sentiment:2026-12-18T15"

    def test_duplicate_dedupe_race_returns_existing_notification(self, client, ids):
        winner_id = str(uuid.uuid4())
        dedupe_key = "negative-sentiment:2026-12-18T15"

        def seed_winner(c: FakeSupabaseClient) -> None:
            c.tables[NOTIFICATIONS].append(
                {
                    "id": winner_id,
                    "workspace_id": ids["workspace"],
                    "user_id": ids["user"],
                    "type": "negative_sentiment_alert",
                    "title": "Negative sentiment spike",
                    "dedupe_key": dedupe_key,
                }
            )

        client.before_next(NOTIFICATIONS, "insert", seed_winner)

        row = svc.create_notification(
            client,
            **_notification_kwargs(ids),
            dedupe_key=dedupe_key,
        )

        assert row["id"] == winner_id
        assert client.count(NOTIFICATIONS) == 1

    def test_blank_dedupe_key_is_rejected(self, client, ids):
        with pytest.raises(NotificationValidationError):
            svc.create_notification(
                client,
                **_notification_kwargs(ids),
                dedupe_key="   ",
            )

        assert client.count(NOTIFICATIONS) == 0

    def test_database_error_is_wrapped(self, client, ids):
        client.fail_next(NOTIFICATIONS, "insert", FakeAPIError("XX000"))
        with pytest.raises(NotificationDatabaseError):
            svc.create_notification(client, **_notification_kwargs(ids))
        assert client.count(NOTIFICATIONS) == 0


# ---------------------------------------------------------------------------
# 5, 6, 7, 8. Email delivery creation
# ---------------------------------------------------------------------------
class TestCreateEmailDelivery:
    def test_creates_pending_delivery(self, client, ids):
        row = svc.create_email_delivery(client, ids["notification"], ids["user"])

        assert row["id"]
        assert row["notification_id"] == ids["notification"]
        assert row["user_id"] == ids["user"]
        assert row["channel"] == "email"
        assert row["provider"] == "resend"
        assert row["status"] == "pending"
        assert row["attempts"] == 0
        assert row["sent_at"] is None
        assert row["last_attempt_at"] is None
        assert client.count(DELIVERIES) == 1

    def test_duplicate_creation_is_idempotent(self, client, ids):
        first = svc.create_email_delivery(client, ids["notification"], ids["user"])
        second = svc.create_email_delivery(client, ids["notification"], ids["user"])

        assert second["id"] == first["id"]
        assert client.count(DELIVERIES) == 1
        assert client.call_count(DELIVERIES, "insert") == 1

    def test_accepts_uuid_arguments(self, client):
        nid, uid = uuid.uuid4(), uuid.uuid4()
        row = svc.create_email_delivery(client, nid, uid)
        assert row["notification_id"] == str(nid)
        assert row["user_id"] == str(uid)

    def test_existing_delivery_for_other_user_is_rejected(self, client, ids):
        client.tables[DELIVERIES].append(
            {
                "id": str(uuid.uuid4()),
                "notification_id": ids["notification"],
                "user_id": ids["other_user"],
                "channel": "email",
                "provider": "resend",
                "status": "pending",
                "attempts": 0,
            }
        )

        with pytest.raises(NotificationValidationError):
            svc.create_email_delivery(client, ids["notification"], ids["user"])
        assert client.count(DELIVERIES) == 1
        assert client.call_count(DELIVERIES, "insert") == 0

    def test_unique_violation_race_returns_winning_row(self, client, ids):
        winner_id = str(uuid.uuid4())

        def seed_winner(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES].append(
                {
                    "id": winner_id,
                    "notification_id": ids["notification"],
                    "user_id": ids["user"],
                    "channel": "email",
                    "provider": "resend",
                    "status": "pending",
                    "attempts": 0,
                }
            )

        # The winner appears after the initial lookup but before our insert,
        # so the fake's unique constraint raises SQLSTATE 23505.
        client.before_next(DELIVERIES, "insert", seed_winner)

        row = svc.create_email_delivery(client, ids["notification"], ids["user"])

        assert row["id"] == winner_id
        assert client.count(DELIVERIES) == 1

    def test_unique_violation_race_with_other_user_is_rejected(self, client, ids):
        def seed_other_users_winner(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES].append(
                {
                    "id": str(uuid.uuid4()),
                    "notification_id": ids["notification"],
                    "user_id": ids["other_user"],
                    "channel": "email",
                    "provider": "resend",
                    "status": "pending",
                    "attempts": 0,
                }
            )

        client.before_next(DELIVERIES, "insert", seed_other_users_winner)

        with pytest.raises(NotificationValidationError):
            svc.create_email_delivery(client, ids["notification"], ids["user"])

    def test_unique_violation_without_findable_row_is_database_error(self, client, ids):
        client.fail_next(DELIVERIES, "insert", FakeAPIError("23505"))

        with pytest.raises(NotificationDatabaseError):
            svc.create_email_delivery(client, ids["notification"], ids["user"])

    def test_unique_violation_code_in_exception_args_is_recognised(self, client, ids):
        winner_id = str(uuid.uuid4())

        def seed_winner(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES].append(
                {
                    "id": winner_id,
                    "notification_id": ids["notification"],
                    "user_id": ids["user"],
                    "channel": "email",
                    "status": "pending",
                    "attempts": 0,
                }
            )

        client.before_next(DELIVERIES, "insert", seed_winner)
        client.fail_next(DELIVERIES, "insert", Exception({"code": "23505"}))

        row = svc.create_email_delivery(client, ids["notification"], ids["user"])
        assert row["id"] == winner_id

    def test_foreign_key_violation_is_validation_error(self, client, ids):
        client.fail_next(DELIVERIES, "insert", FakeAPIError("23503"))

        with pytest.raises(NotificationValidationError):
            svc.create_email_delivery(client, ids["notification"], ids["user"])
        assert client.count(DELIVERIES) == 0

    def test_other_insert_errors_are_database_errors(self, client, ids):
        client.fail_next(DELIVERIES, "insert", FakeAPIError("XX000"))

        with pytest.raises(NotificationDatabaseError):
            svc.create_email_delivery(client, ids["notification"], ids["user"])

    def test_lookup_error_is_database_error(self, client, ids):
        client.fail_next(DELIVERIES, "select", FakeAPIError("XX000"))

        with pytest.raises(NotificationDatabaseError):
            svc.create_email_delivery(client, ids["notification"], ids["user"])
        assert client.call_count(DELIVERIES, "insert") == 0

    @pytest.mark.parametrize("bad", ["", "   ", None])
    def test_invalid_identifiers_are_rejected(self, client, ids, bad):
        with pytest.raises(NotificationValidationError):
            svc.create_email_delivery(client, bad, ids["user"])
        with pytest.raises(NotificationValidationError):
            svc.create_email_delivery(client, ids["notification"], bad)


# ---------------------------------------------------------------------------
# 9. Delivery updates
# ---------------------------------------------------------------------------
class TestUpdateEmailDelivery:
    def test_failed_update_increments_attempts_and_timestamps(self, client, ids):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(client, delivery["id"], "failed", error_code="smtp_timeout")

        assert row["status"] == "failed"
        assert row["attempts"] == 1
        assert row["error_code"] == "smtp_timeout"
        assert row["sent_at"] is None
        assert row["last_attempt_at"] is not None
        assert datetime.fromisoformat(row["updated_at"]) > datetime.fromisoformat(OLD_TS)
        assert datetime.fromisoformat(row["last_attempt_at"]) > datetime.fromisoformat(OLD_TS)
        assert _stored_delivery(client)["attempts"] == 1

    def test_attempts_accumulate_across_updates(self, client, ids):
        delivery = _make_delivery(client, ids)

        svc.update_email_delivery(client, delivery["id"], "failed", error_code="e1")
        row = svc.update_email_delivery(client, delivery["id"], "failed", error_code="e2")

        assert row["attempts"] == 2
        assert row["error_code"] == "e2"

    def test_sent_update_sets_sent_at_and_clears_error(self, client, ids):
        delivery = _make_delivery(client, ids)
        svc.update_email_delivery(client, delivery["id"], "failed", error_code="boom")

        row = svc.update_email_delivery(
            client, delivery["id"], "sent", provider_message_id="msg_123"
        )

        assert row["status"] == "sent"
        assert row["attempts"] == 2
        assert row["sent_at"] is not None
        datetime.fromisoformat(row["sent_at"])
        assert row["error_code"] is None
        assert row["provider_message_id"] == "msg_123"

    def test_sent_at_only_populated_for_sent_status(self, client, ids):
        delivery = _make_delivery(client, ids)

        pending = svc.update_email_delivery(client, delivery["id"], "pending")
        failed = svc.update_email_delivery(client, delivery["id"], "failed", error_code="e")

        assert pending["sent_at"] is None
        assert failed["sent_at"] is None

    def test_provider_message_id_is_stripped_and_optional(self, client, ids):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(
            client, delivery["id"], "failed", provider_message_id="  msg_9  "
        )
        assert row["provider_message_id"] == "msg_9"

        row = svc.update_email_delivery(client, delivery["id"], "failed", provider_message_id="   ")
        assert row["provider_message_id"] == "msg_9"  # blank value is ignored

    def test_provider_message_id_too_long_is_rejected(self, client, ids):
        delivery = _make_delivery(client, ids)

        with pytest.raises(NotificationValidationError):
            svc.update_email_delivery(client, delivery["id"], "sent", provider_message_id="x" * 256)
        assert _stored_delivery(client)["status"] == "pending"

    def test_update_requests_representation_of_updated_row(self, client, ids):
        delivery = _make_delivery(client, ids)

        svc.update_email_delivery(client, delivery["id"], "failed", error_code="e")

        assert client.last_update_returning is not None
        assert "representation" in str(client.last_update_returning)

    def test_update_accepts_uuid_delivery_id(self, client, ids):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(client, uuid.UUID(delivery["id"]), "failed", error_code="e")
        assert row["id"] == delivery["id"]

    def test_database_errors_are_wrapped(self, client, ids):
        delivery = _make_delivery(client, ids)

        client.fail_next(DELIVERIES, "select", FakeAPIError("XX000"))
        with pytest.raises(NotificationDatabaseError):
            svc.update_email_delivery(client, delivery["id"], "failed")

        client.fail_next(DELIVERIES, "update", FakeAPIError("XX000"))
        with pytest.raises(NotificationDatabaseError):
            svc.update_email_delivery(client, delivery["id"], "failed")
        assert _stored_delivery(client)["attempts"] == 0


# ---------------------------------------------------------------------------
# 10 & 11. Sent deliveries are terminal
# ---------------------------------------------------------------------------
class TestSentDeliveries:
    @pytest.mark.parametrize("new_status", ["pending", "failed"])
    def test_sent_cannot_transition_to_other_status(self, client, ids, new_status):
        delivery = _make_delivery(client, ids)
        sent = svc.update_email_delivery(
            client, delivery["id"], "sent", provider_message_id="msg_1"
        )
        snapshot = copy.deepcopy(_stored_delivery(client))

        with pytest.raises(NotificationValidationError):
            svc.update_email_delivery(client, delivery["id"], new_status, error_code="late_failure")

        assert _stored_delivery(client) == snapshot
        assert _stored_delivery(client)["status"] == "sent"
        assert _stored_delivery(client)["sent_at"] == sent["sent_at"]
        assert _stored_delivery(client)["error_code"] is None

    def test_repeating_sent_update_is_idempotent(self, client, ids):
        delivery = _make_delivery(client, ids)
        first = svc.update_email_delivery(
            client, delivery["id"], "sent", provider_message_id="msg_1"
        )
        update_calls_before = client.call_count(DELIVERIES, "update")

        second = svc.update_email_delivery(
            client, delivery["id"], "sent", provider_message_id="msg_other"
        )

        assert second["status"] == "sent"
        assert second["attempts"] == first["attempts"] == 1
        assert second["sent_at"] == first["sent_at"]
        assert second["provider_message_id"] == "msg_1"
        assert client.call_count(DELIVERIES, "update") == update_calls_before


# ---------------------------------------------------------------------------
# 12. Missing rows and concurrency
# ---------------------------------------------------------------------------
class TestMissingAndConcurrent:
    def test_missing_delivery_raises_not_found(self, client):
        with pytest.raises(NotificationNotFoundError):
            svc.update_email_delivery(client, str(uuid.uuid4()), "failed")

    def test_concurrent_attempt_change_raises_conflict(self, client, ids):
        delivery = _make_delivery(client, ids)

        def concurrent_writer(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES][0]["attempts"] = 5

        client.before_next(DELIVERIES, "update", concurrent_writer)

        with pytest.raises(NotificationConflictError):
            svc.update_email_delivery(client, delivery["id"], "failed", error_code="e")

        stored = _stored_delivery(client)
        assert stored["attempts"] == 5  # the other writer's value is untouched
        assert stored["status"] == "pending"

    def test_concurrent_transition_to_sent_is_not_overwritten(self, client, ids):
        delivery = _make_delivery(client, ids)

        def concurrent_sent(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES][0]["status"] = "sent"
            c.tables[DELIVERIES][0]["sent_at"] = _utc_now()

        client.before_next(DELIVERIES, "update", concurrent_sent)

        with pytest.raises(NotificationConflictError):
            svc.update_email_delivery(client, delivery["id"], "failed", error_code="e")

        stored = _stored_delivery(client)
        assert stored["status"] == "sent"
        assert stored["sent_at"] is not None
        assert stored["attempts"] == 0

    def test_row_deleted_between_lookup_and_update_raises_not_found(self, client, ids):
        delivery = _make_delivery(client, ids)

        def concurrent_delete(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES].clear()

        client.before_next(DELIVERIES, "update", concurrent_delete)

        with pytest.raises(NotificationNotFoundError):
            svc.update_email_delivery(client, delivery["id"], "failed")

    def test_recheck_database_error_is_wrapped(self, client, ids):
        delivery = _make_delivery(client, ids)

        def concurrent_writer(c: FakeSupabaseClient) -> None:
            c.tables[DELIVERIES][0]["attempts"] = 9
            # Fail the second select (the post-conflict recheck).
            c.fail_next(DELIVERIES, "select", FakeAPIError("XX000"))

        client.before_next(DELIVERIES, "update", concurrent_writer)

        with pytest.raises(NotificationDatabaseError):
            svc.update_email_delivery(client, delivery["id"], "failed")


# ---------------------------------------------------------------------------
# 13. Invalid statuses
# ---------------------------------------------------------------------------
class TestStatusValidation:
    @pytest.mark.parametrize(
        "bad_status",
        ["bogus", "SENT", "Pending", "", " sent", "delivered", None, 123, ["sent"]],
    )
    def test_invalid_status_is_rejected(self, client, ids, bad_status):
        delivery = _make_delivery(client, ids)
        snapshot = copy.deepcopy(_stored_delivery(client))

        with pytest.raises(NotificationValidationError):
            svc.update_email_delivery(client, delivery["id"], bad_status)

        assert _stored_delivery(client) == snapshot
        assert client.call_count(DELIVERIES, "update") == 0

    @pytest.mark.parametrize("good_status", ["pending", "sent", "failed"])
    def test_valid_statuses_are_accepted(self, client, ids, good_status):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(client, delivery["id"], good_status)

        assert row["status"] == good_status

    @pytest.mark.parametrize("bad_id", ["", "   ", None])
    def test_invalid_delivery_id_is_rejected(self, client, bad_id):
        with pytest.raises(NotificationValidationError):
            svc.update_email_delivery(client, bad_id, "failed")


# ---------------------------------------------------------------------------
# 14. Error code sanitisation
# ---------------------------------------------------------------------------
class TestErrorCodeSanitisation:
    @pytest.mark.parametrize(
        "unsafe",
        [
            "Traceback (most recent call last): secret token=abc",
            "contains spaces",
            "bad/code",
            "semi;colon",
            "pässword",
            "x" * 65,
            "",
            500,
            ["list"],
        ],
    )
    def test_unsafe_error_codes_use_fallback(self, client, ids, unsafe):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(client, delivery["id"], "failed", error_code=unsafe)

        assert row["error_code"] == "unknown_error"
        assert _stored_delivery(client)["error_code"] == "unknown_error"

    @pytest.mark.parametrize(
        "safe", ["smtp_550", "rate-limited", "resend.429", "ns:code_1", "A" * 64]
    )
    def test_safe_error_codes_are_preserved(self, client, ids, safe):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(client, delivery["id"], "failed", error_code=safe)

        assert row["error_code"] == safe

    def test_missing_error_code_is_stored_as_none(self, client, ids):
        delivery = _make_delivery(client, ids)

        row = svc.update_email_delivery(client, delivery["id"], "failed")

        assert row["error_code"] is None
