"""Notification service for SocialPulse AI (Day 5).

Synchronous service functions following the ``sync_jobs.py`` pattern: the
Supabase ``Client`` is injected as the first argument and is never created here.

Scope:
- Notification preferences (read with defaults, upsert).
- Canonical in-app notification records (always persisted).
- Email delivery tracking rows (no sending; Resend integration comes later).

Security notes:
- Raw exception messages are never persisted or logged; only exception types.
- ``error_code`` values are restricted to a short, safe character set.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from supabase import Client

try:  # postgrest exposes ReturnMethod in most supported versions
    from postgrest import ReturnMethod
except ImportError:  # pragma: no cover - depends on installed postgrest version
    ReturnMethod = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

PREFERENCES_TABLE = "notification_preferences"
NOTIFICATIONS_TABLE = "notifications"
DELIVERIES_TABLE = "notification_deliveries"

EMAIL_CHANNEL = "email"
EMAIL_PROVIDER = "resend"

DELIVERY_STATUS_PENDING = "pending"
DELIVERY_STATUS_SENT = "sent"
DELIVERY_STATUS_FAILED = "failed"
VALID_DELIVERY_STATUSES: frozenset[str] = frozenset(
    {DELIVERY_STATUS_PENDING, DELIVERY_STATUS_SENT, DELIVERY_STATUS_FAILED}
)

# PostgreSQL SQLSTATE codes.
_PG_UNIQUE_VIOLATION = "23505"
_PG_FOREIGN_KEY_VIOLATION = "23503"

_ERROR_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
_FALLBACK_ERROR_CODE = "unknown_error"
_MAX_PROVIDER_MESSAGE_ID_LENGTH = 255


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class NotificationServiceError(Exception):
    """Base class for notification service errors."""


class NotificationValidationError(NotificationServiceError):
    """Raised when caller-supplied input is invalid."""


class NotificationNotFoundError(NotificationServiceError):
    """Raised when an expected row does not exist."""


class NotificationConflictError(NotificationServiceError):
    """Raised when a concurrent modification prevents an update."""


class NotificationDatabaseError(NotificationServiceError):
    """Raised when a database operation fails."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _require_id(name: str, value: str | UUID) -> str:
    """Return ``value`` as a non-empty string identifier or raise."""
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str) or not value.strip():
        raise NotificationValidationError(f"{name} must be a non-empty string")
    return value.strip()


def _require_text(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NotificationValidationError(f"{name} must be a non-empty string")
    return value


def _optional_text(name: str, value: str | None) -> str | None:
    if value is not None and not isinstance(value, str):
        raise NotificationValidationError(f"{name} must be a string or None")
    return value


def _validate_actions(actions: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if actions is None:
        return []
    if not isinstance(actions, list) or not all(isinstance(a, dict) for a in actions):
        raise NotificationValidationError("actions must be a list of dictionaries or None")
    return [dict(a) for a in actions]


def _require_bool(name: str, value: bool) -> bool:
    if not isinstance(value, bool):
        raise NotificationValidationError(f"{name} must be a boolean")
    return value


def _normalize_status(status: str) -> str:
    if not isinstance(status, str) or status not in VALID_DELIVERY_STATUSES:
        raise NotificationValidationError(
            f"status must be one of: {', '.join(sorted(VALID_DELIVERY_STATUSES))}"
        )
    return status


def _sanitize_error_code(error_code: str | None) -> str | None:
    """Allow only short, symbol-limited codes; never store free-form messages."""
    if error_code is None:
        return None
    if isinstance(error_code, str) and _ERROR_CODE_PATTERN.match(error_code):
        return error_code
    return _FALLBACK_ERROR_CODE


def _sanitize_provider_message_id(provider_message_id: str | None) -> str | None:
    if provider_message_id is None:
        return None
    if not isinstance(provider_message_id, str):
        raise NotificationValidationError("provider_message_id must be a string")
    cleaned = provider_message_id.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_PROVIDER_MESSAGE_ID_LENGTH:
        raise NotificationValidationError("provider_message_id is too long")
    return cleaned


def _pg_error_code(exc: BaseException) -> str | None:
    """Best-effort extraction of a SQLSTATE code from a postgrest-style error."""
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        return code
    if exc.args and isinstance(exc.args[0], dict):
        arg_code = exc.args[0].get("code")
        if isinstance(arg_code, str):
            return arg_code
    return None


def _log_db_failure(operation: str, exc: BaseException) -> None:
    # Exception type only: messages may contain payload fragments.
    logger.error(
        "Notification DB operation failed: operation=%s error_type=%s",
        operation,
        type(exc).__name__,
    )


def _first_row(data: Any) -> dict[str, Any] | None:
    """Return the first row of a ``.execute().data`` payload, if any."""
    if isinstance(data, list):
        return data[0] if data else None
    if isinstance(data, dict):
        return data
    return None


def _ensure_delivery_owner(delivery: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Return ``delivery`` only if it belongs to ``user_id``; never leak others'."""
    if str(delivery.get("user_id")) != user_id:
        logger.warning("Email delivery ownership mismatch for notification")
        raise NotificationValidationError(
            "Notification does not exist or does not belong to the user"
        )
    return delivery


def _fetch_delivery_by_notification(client: Client, notification_id: str) -> dict[str, Any] | None:
    response = (
        client.table(DELIVERIES_TABLE)
        .select("*")
        .eq("notification_id", notification_id)
        .eq("channel", EMAIL_CHANNEL)
        .limit(1)
        .execute()
    )
    return _first_row(response.data)


def _fetch_delivery_by_id(client: Client, delivery_id: str) -> dict[str, Any] | None:
    response = client.table(DELIVERIES_TABLE).select("*").eq("id", delivery_id).limit(1).execute()
    return _first_row(response.data)


def _update_returning_representation(table: Any, payload: dict[str, Any]) -> Any:
    """Start an update that explicitly asks PostgREST to return the updated rows."""
    returning = ReturnMethod.representation if ReturnMethod is not None else "representation"
    try:
        return table.update(payload, returning=returning)
    except TypeError:
        # Client version without a ``returning`` argument: representation is
        # already the default there.
        return table.update(payload)


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------
def get_notification_preferences(client: Client, user_id: str | UUID) -> dict[str, Any]:
    """Return stored preferences for ``user_id`` or defaults if none exist."""
    uid = _require_id("user_id", user_id)

    try:
        response = client.table(PREFERENCES_TABLE).select("*").eq("user_id", uid).limit(1).execute()
    except Exception as exc:
        _log_db_failure("get_notification_preferences", exc)
        raise NotificationDatabaseError("Failed to load notification preferences") from exc

    row = _first_row(response.data)
    if row is not None:
        return row

    return {
        "user_id": uid,
        "in_app_enabled": True,
        "email_enabled": True,
        "created_at": None,
        "updated_at": None,
    }


def update_notification_preferences(
    client: Client,
    user_id: str | UUID,
    in_app_enabled: bool,
    email_enabled: bool,
) -> dict[str, Any]:
    """Upsert preferences by ``user_id`` and return the saved row."""
    uid = _require_id("user_id", user_id)
    payload = {
        "user_id": uid,
        "in_app_enabled": _require_bool("in_app_enabled", in_app_enabled),
        "email_enabled": _require_bool("email_enabled", email_enabled),
        "updated_at": _utc_now_iso(),
    }

    try:
        response = client.table(PREFERENCES_TABLE).upsert(payload, on_conflict="user_id").execute()
    except Exception as exc:
        _log_db_failure("update_notification_preferences", exc)
        raise NotificationDatabaseError("Failed to save notification preferences") from exc

    row = _first_row(response.data)
    if row is None:
        logger.error("Preference upsert returned no row")
        raise NotificationDatabaseError("Notification preferences were not saved")
    return row


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def _fetch_notification_by_dedupe_key(
    client: Client,
    workspace_id: str,
    user_id: str,
    dedupe_key: str,
) -> dict[str, Any] | None:
    """Find an existing notification for the same workspace member and key."""
    response = (
        client.table(NOTIFICATIONS_TABLE)
        .select("*")
        .eq("workspace_id", workspace_id)
        .eq("user_id", user_id)
        .eq("dedupe_key", dedupe_key)
        .limit(1)
        .execute()
    )
    return _first_row(response.data)


def create_notification(
    client: Client,
    workspace_id: str | UUID,
    user_id: str | UUID,
    type: str,
    title: str,
    body: str | None = None,
    actions: list[dict[str, Any]] | None = None,
    entity_type: str | None = None,
    entity_id: str | UUID | None = None,
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    """Insert a notification, returning the existing row on a dedupe race.

    The record is always persisted; preferences only govern channel delivery.
    """
    payload: dict[str, Any] = {
        "workspace_id": _require_id("workspace_id", workspace_id),
        "user_id": _require_id("user_id", user_id),
        "type": _require_text("type", type),
        "title": _require_text("title", title),
        "body": _optional_text("body", body),
        "actions": _validate_actions(actions),
        "entity_type": _optional_text("entity_type", entity_type),
        "entity_id": (_require_id("entity_id", entity_id) if entity_id is not None else None),
    }

    if dedupe_key is not None:
        payload["dedupe_key"] = _require_text("dedupe_key", dedupe_key)

    try:
        response = client.table(NOTIFICATIONS_TABLE).insert(payload).execute()
    except Exception as exc:
        if dedupe_key is not None and _pg_error_code(exc) == _PG_UNIQUE_VIOLATION:
            try:
                existing = _fetch_notification_by_dedupe_key(
                    client,
                    payload["workspace_id"],
                    payload["user_id"],
                    payload["dedupe_key"],
                )
            except Exception as lookup_exc:
                _log_db_failure("fetch_notification_after_dedupe_conflict", lookup_exc)
                raise NotificationDatabaseError(
                    "Failed to resolve duplicate notification"
                ) from lookup_exc

            if existing is not None:
                return existing

        _log_db_failure("create_notification", exc)
        raise NotificationDatabaseError("Failed to create notification") from exc

    row = _first_row(response.data)
    if row is None:
        logger.error("Notification insert returned no row")
        raise NotificationDatabaseError("Notification was not created")

    logger.info(
        "Notification created: notification_id=%s type=%s",
        row.get("id"),
        payload["type"],
    )
    return row


# ---------------------------------------------------------------------------
# Email deliveries
# ---------------------------------------------------------------------------
def create_email_delivery(
    client: Client,
    notification_id: str | UUID,
    user_id: str | UUID,
) -> dict[str, Any]:
    """Create a pending email delivery, or return the existing one.

    Idempotent per ``(notification_id, channel)``: duplicates (including races
    caught by the unique constraint) return the already-stored row, but only
    if it belongs to ``user_id``.
    """
    nid = _require_id("notification_id", notification_id)
    uid = _require_id("user_id", user_id)

    try:
        existing = _fetch_delivery_by_notification(client, nid)
    except Exception as exc:
        _log_db_failure("create_email_delivery.lookup", exc)
        raise NotificationDatabaseError("Failed to look up email delivery") from exc

    if existing is not None:
        return _ensure_delivery_owner(existing, uid)

    payload = {
        "notification_id": nid,
        "user_id": uid,
        "channel": EMAIL_CHANNEL,
        "provider": EMAIL_PROVIDER,
        "status": DELIVERY_STATUS_PENDING,
        "attempts": 0,
    }

    try:
        response = client.table(DELIVERIES_TABLE).insert(payload).execute()
    except Exception as exc:
        pg_code = _pg_error_code(exc)

        if pg_code == _PG_UNIQUE_VIOLATION:
            # Lost a race with another writer; return the winning row.
            try:
                winner = _fetch_delivery_by_notification(client, nid)
            except Exception as lookup_exc:
                _log_db_failure("create_email_delivery.recheck", lookup_exc)
                raise NotificationDatabaseError("Failed to look up email delivery") from lookup_exc
            if winner is not None:
                return _ensure_delivery_owner(winner, uid)
            _log_db_failure("create_email_delivery.duplicate_missing", exc)
            raise NotificationDatabaseError("Failed to create email delivery") from exc

        if pg_code == _PG_FOREIGN_KEY_VIOLATION:
            # Missing notification, or user_id does not own the notification.
            _log_db_failure("create_email_delivery.foreign_key", exc)
            raise NotificationValidationError(
                "Notification does not exist or does not belong to the user"
            ) from exc

        _log_db_failure("create_email_delivery.insert", exc)
        raise NotificationDatabaseError("Failed to create email delivery") from exc

    row = _first_row(response.data)
    if row is None:
        logger.error("Email delivery insert returned no row")
        raise NotificationDatabaseError("Email delivery was not created")

    logger.info(
        "Email delivery created: delivery_id=%s notification_id=%s",
        row.get("id"),
        nid,
    )
    return row


def update_email_delivery(
    client: Client,
    delivery_id: str | UUID,
    status: str,
    error_code: str | None = None,
    provider_message_id: str | None = None,
) -> dict[str, Any]:
    """Record a delivery attempt outcome and return the updated row.

    Increments ``attempts``, sets ``last_attempt_at`` and ``updated_at``, and
    populates ``sent_at`` only when ``status == 'sent'``. A delivery already
    marked ``sent`` is terminal: it cannot move to another status, and a repeat
    ``sent`` update returns the stored row unchanged. The attempts increment is
    guarded with optimistic concurrency so concurrent updates are not lost.
    """
    did = _require_id("delivery_id", delivery_id)
    normalized_status = _normalize_status(status)
    safe_error_code = _sanitize_error_code(error_code)
    safe_provider_message_id = _sanitize_provider_message_id(provider_message_id)

    try:
        current = _fetch_delivery_by_id(client, did)
    except Exception as exc:
        _log_db_failure("update_email_delivery.lookup", exc)
        raise NotificationDatabaseError("Failed to load email delivery") from exc

    if current is None:
        raise NotificationNotFoundError("Email delivery not found")

    if current.get("status") == DELIVERY_STATUS_SENT:
        if normalized_status == DELIVERY_STATUS_SENT:
            # Idempotent: already sent, leave attempts/sent_at untouched.
            return current
        raise NotificationValidationError("Email delivery is already sent and cannot change status")

    current_attempts = current.get("attempts")
    if not isinstance(current_attempts, int) or isinstance(current_attempts, bool):
        current_attempts = 0

    now = _utc_now_iso()
    update_payload: dict[str, Any] = {
        "status": normalized_status,
        "attempts": current_attempts + 1,
        "last_attempt_at": now,
        "updated_at": now,
    }

    if normalized_status == DELIVERY_STATUS_SENT:
        update_payload["sent_at"] = now
        update_payload["error_code"] = None  # clear any earlier failure code
    else:
        update_payload["sent_at"] = None  # sent_at only ever set for sent rows
        update_payload["error_code"] = safe_error_code

    if safe_provider_message_id is not None:
        update_payload["provider_message_id"] = safe_provider_message_id

    try:
        response = (
            _update_returning_representation(client.table(DELIVERIES_TABLE), update_payload)
            .eq("id", did)
            .eq("attempts", current_attempts)  # optimistic concurrency guard
            .neq("status", DELIVERY_STATUS_SENT)  # never overwrite a sent row
            .execute()
        )
    except Exception as exc:
        _log_db_failure("update_email_delivery.update", exc)
        raise NotificationDatabaseError("Failed to update email delivery") from exc

    row = _first_row(response.data)
    if row is None:
        # Either the row vanished or another writer changed it first.
        try:
            latest = _fetch_delivery_by_id(client, did)
        except Exception as exc:
            _log_db_failure("update_email_delivery.recheck", exc)
            raise NotificationDatabaseError("Failed to update email delivery") from exc

        if latest is None:
            raise NotificationNotFoundError("Email delivery not found")
        raise NotificationConflictError(
            "Email delivery was modified concurrently; retry the update"
        )

    logger.info(
        "Email delivery updated: delivery_id=%s status=%s attempts=%s",
        did,
        normalized_status,
        row.get("attempts"),
    )
    return row
