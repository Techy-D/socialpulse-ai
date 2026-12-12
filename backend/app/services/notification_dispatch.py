"""Notification dispatch orchestration (Day 5).

Persists the canonical in-app notification, then attempts email delivery to
the authenticated user's own address. Independent of FastAPI; the Supabase
client is injected and never created here.

Semantics:
- The notification is always persisted. ``in_app_enabled`` only controls
  frontend visibility, never persistence.
- ``email_enabled`` is enforced by ``send_notification_email``.
- A missing or invalid email on the user skips email only; the in-app record
  is kept.
- Database/service errors are never swallowed. If email handling raises after
  the notification was created, the error propagates (the notification
  remains persisted).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from supabase import Client

from app.services.notification_email import (
    EmailSendResult,
    send_notification_email,
    validate_recipient_email,
)
from app.services.notifications import (
    NotificationValidationError,
    create_notification,
)

logger = logging.getLogger(__name__)

REASON_MISSING_EMAIL = "missing_email"
REASON_INVALID_EMAIL = "invalid_email"


@dataclass(frozen=True)
class DispatchResult:
    """Outcome of ``dispatch_notification``."""

    notification: dict[str, Any]
    email: EmailSendResult | None = None
    email_attempted: bool = False
    email_skipped_reason: str | None = None


def _require_user_id(current_user: dict[str, Any]) -> str:
    if not isinstance(current_user, dict):
        raise NotificationValidationError("current_user must be a dictionary")

    uid = current_user.get("id")
    if uid is None or not str(uid).strip():
        raise NotificationValidationError("current_user id is required")

    return str(uid).strip()


def _user_email(current_user: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return ``(email, skip_reason)``; exactly one is None."""
    raw = current_user.get("email")

    if not isinstance(raw, str) or not raw.strip():
        return None, REASON_MISSING_EMAIL

    try:
        return validate_recipient_email(raw), None
    except NotificationValidationError:
        return None, REASON_INVALID_EMAIL


def dispatch_notification(
    client: Client,
    current_user: dict[str, Any],
    workspace_id: str | UUID,
    type: str,
    title: str,
    body: str | None = None,
    actions: list[dict[str, Any]] | None = None,
    entity_type: str | None = None,
    entity_id: str | UUID | None = None,
    http_client: httpx.Client | None = None,
) -> DispatchResult:
    """Persist a notification for ``current_user`` and attempt email delivery.

    The recipient is always taken from ``current_user["email"]``; callers
    cannot supply an address.

    Raises:
        NotificationValidationError: invalid user or notification fields
            (nothing is created).
        NotificationServiceError subclasses: database failures, from either
            notification creation or email delivery handling.
    """
    user_id = _require_user_id(current_user)

    notification = create_notification(
        client,
        workspace_id,
        user_id,
        type,
        title,
        body=body,
        actions=actions,
        entity_type=entity_type,
        entity_id=entity_id,
    )

    email, skip_reason = _user_email(current_user)

    if email is None:
        logger.info(
            "Notification email not attempted: notification_id=%s reason=%s",
            notification.get("id"),
            skip_reason,
        )
        return DispatchResult(
            notification=notification,
            email=None,
            email_attempted=False,
            email_skipped_reason=skip_reason,
        )

    outcome = send_notification_email(
        client,
        notification,
        email,
        http_client=http_client,
    )

    return DispatchResult(
        notification=notification,
        email=outcome,
        email_attempted=True,
    )
