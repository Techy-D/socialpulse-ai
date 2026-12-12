"""Notification API (Day 5).

All endpoints are authenticated and scoped to ``current_user["id"]``. The
service-role client bypasses RLS, so every query and mutation filters by the
authenticated user ID explicitly.

No endpoint here creates notifications, sends emails, or accepts recipient
addresses; those remain backend-internal.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from supabase import Client

from app.core.auth import get_current_user
from app.db.supabase_client import get_supabase_client
from app.services.notifications import (
    NotificationServiceError,
    NotificationValidationError,
    get_notification_preferences,
    update_notification_preferences,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/notifications", tags=["notifications"])

NOTIFICATIONS_TABLE = "notifications"
DELIVERIES_TABLE = "notification_deliveries"

# Explicit column allowlists (never select * from these tables).
_NOTIFICATION_COLUMNS = (
    "id,workspace_id,type,title,body,actions,entity_type,entity_id,read_at,created_at"
)
_DELIVERY_COLUMNS = (
    "id,notification_id,channel,provider,status,attempts,error_code,"
    "last_attempt_at,sent_at,created_at,updated_at"
)

_DB_ERRORS = (RuntimeError, APIError, httpx.HTTPError)

CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
SupabaseClient = Annotated[Client, Depends(get_supabase_client)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100_000)]


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class NotificationOut(BaseModel):
    id: UUID
    workspace_id: UUID
    type: str
    title: str
    body: str | None = None
    actions: list[dict[str, Any]] = Field(default_factory=list)
    entity_type: str | None = None
    entity_id: str | None = None
    read_at: datetime | None = None
    created_at: datetime


class NotificationListResponse(BaseModel):
    items: list[NotificationOut]
    limit: int
    offset: int
    has_more: bool


class PreferencesOut(BaseModel):
    in_app_enabled: bool
    email_enabled: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


class PreferencesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    in_app_enabled: StrictBool
    email_enabled: StrictBool


class DeliveryOut(BaseModel):
    id: UUID
    notification_id: UUID
    channel: str
    provider: str
    status: str
    attempts: int
    error_code: str | None = None
    last_attempt_at: datetime | None = None
    sent_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class DeliveryListResponse(BaseModel):
    items: list[DeliveryOut]
    limit: int
    offset: int
    has_more: bool


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _user_id(current_user: dict[str, Any]) -> str:
    uid = current_user.get("id") if isinstance(current_user, dict) else None
    if uid is None or not str(uid).strip():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return str(uid)


def _unavailable(operation: str, exc: BaseException) -> HTTPException:
    # Exception type only: messages may contain payload fragments or secrets.
    logger.error(
        "Notifications API database failure: operation=%s error_type=%s",
        operation,
        type(exc).__name__,
    )
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Notification service is temporarily unavailable",
    )


def _service_error(operation: str, exc: NotificationServiceError) -> HTTPException:
    if isinstance(exc, NotificationValidationError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid request")
    logger.error(
        "Notifications API service failure: operation=%s error_type=%s",
        operation,
        type(exc).__name__,
    )
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Notification service is temporarily unavailable",
    )


def _notification_out(row: dict[str, Any]) -> NotificationOut:
    data = dict(row)
    data["actions"] = data.get("actions") or []
    if data.get("entity_id") is not None:
        data["entity_id"] = str(data["entity_id"])
    return NotificationOut.model_validate(data)


def _page(rows: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], bool]:
    """Split a ``limit + 1`` fetch into (page rows, has_more)."""
    return rows[:limit], len(rows) > limit


# ---------------------------------------------------------------------------
# Endpoints
# NOTE: static paths (/preferences, /deliveries) do not collide with
# PATCH /{notification_id}/read because the methods and shapes differ.
# ---------------------------------------------------------------------------
@router.get("", response_model=NotificationListResponse)
def list_notifications(
    current_user: CurrentUser,
    client: SupabaseClient,
    limit: Limit = 20,
    offset: Offset = 0,
) -> NotificationListResponse:
    uid = _user_id(current_user)
    try:
        response = (
            client.table(NOTIFICATIONS_TABLE)
            .select(_NOTIFICATION_COLUMNS)
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .order("id", desc=True)  # deterministic tiebreaker
            .range(offset, offset + limit)  # inclusive: fetches limit + 1 rows
            .execute()
        )
    except _DB_ERRORS as exc:
        raise _unavailable("list_notifications", exc) from None

    rows, has_more = _page(response.data or [], limit)
    return NotificationListResponse(
        items=[_notification_out(r) for r in rows],
        limit=limit,
        offset=offset,
        has_more=has_more,
    )


@router.patch("/{notification_id}/read", response_model=NotificationOut)
def mark_notification_read(
    notification_id: UUID,
    current_user: CurrentUser,
    client: SupabaseClient,
) -> NotificationOut:
    uid = _user_id(current_user)
    nid = str(notification_id)
    not_found = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found"
    )

    try:
        existing = (
            client.table(NOTIFICATIONS_TABLE)
            .select(_NOTIFICATION_COLUMNS)
            .eq("id", nid)
            .eq("user_id", uid)
            .limit(1)
            .execute()
        ).data or []
        if not existing:
            raise not_found

        # Already read: keep the original read_at (idempotent).
        if existing[0].get("read_at") is not None:
            return _notification_out(existing[0])

        updated = (
            client.table(NOTIFICATIONS_TABLE)
            .update({"read_at": datetime.now(UTC).isoformat()})
            .eq("id", nid)
            .eq("user_id", uid)
            .is_("read_at", "null")  # never overwrite a concurrent read
            .execute()
        ).data or []

        if updated:
            return _notification_out({**existing[0], **updated[0]})

        if not updated:
            # Lost a race with another read, or the row vanished: re-check.
            latest = (
                client.table(NOTIFICATIONS_TABLE)
                .select(_NOTIFICATION_COLUMNS)
                .eq("id", nid)
                .eq("user_id", uid)
                .limit(1)
                .execute()
            ).data or []
            if not latest:
                raise not_found
            return _notification_out(latest[0])
    except HTTPException:
        raise
    except _DB_ERRORS as exc:
        raise _unavailable("mark_notification_read", exc) from None

    # Re-select through the allowlist rather than trusting the update payload.
    return (
        _notification_out({**existing[0], **updated[0]})
        if updated
        else _notification_out(latest[0])
    )


@router.get("/preferences", response_model=PreferencesOut)
def get_preferences(
    current_user: CurrentUser,
    client: SupabaseClient,
) -> PreferencesOut:
    uid = _user_id(current_user)
    try:
        row = get_notification_preferences(client, uid)
    except NotificationServiceError as exc:
        raise _service_error("get_preferences", exc) from None
    except _DB_ERRORS as exc:
        raise _unavailable("get_preferences", exc) from None
    return PreferencesOut.model_validate(row)


@router.put("/preferences", response_model=PreferencesOut)
def put_preferences(
    payload: PreferencesUpdate,
    current_user: CurrentUser,
    client: SupabaseClient,
) -> PreferencesOut:
    uid = _user_id(current_user)
    try:
        row = update_notification_preferences(
            client,
            uid,
            in_app_enabled=payload.in_app_enabled,
            email_enabled=payload.email_enabled,
        )
    except NotificationServiceError as exc:
        raise _service_error("put_preferences", exc) from None
    except _DB_ERRORS as exc:
        raise _unavailable("put_preferences", exc) from None
    return PreferencesOut.model_validate(row)


@router.get("/deliveries", response_model=DeliveryListResponse)
def list_deliveries(
    current_user: CurrentUser,
    client: SupabaseClient,
    limit: Limit = 20,
    offset: Offset = 0,
) -> DeliveryListResponse:
    uid = _user_id(current_user)
    try:
        response = (
            client.table(DELIVERIES_TABLE)
            .select(_DELIVERY_COLUMNS)  # excludes user_id and provider_message_id
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .order("id", desc=True)
            .range(offset, offset + limit)
            .execute()
        )
    except _DB_ERRORS as exc:
        raise _unavailable("list_deliveries", exc) from None

    rows, has_more = _page(response.data or [], limit)
    return DeliveryListResponse(
        items=[DeliveryOut.model_validate(r) for r in rows],
        limit=limit,
        offset=offset,
        has_more=has_more,
    )
