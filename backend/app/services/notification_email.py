"""Resend email delivery for SocialPulse AI notifications (Day 5).

Synchronous service following the same conventions as ``notifications.py``:
the Supabase ``Client`` is injected and never created here.

Flow for ``send_notification_email``:
1. Validate input (no database access yet).
2. Check the user's ``email_enabled`` preference; if disabled, return
   ``skipped`` without creating a delivery or touching the notification.
3. Create (or fetch) the idempotent delivery row. A ``sent`` delivery is
   never resent; ``pending`` and ``failed`` deliveries are (re)tried.
4. Send through the Resend REST API.
5. Mark the delivery ``sent`` (with provider message ID) only after a valid
   successful provider response, otherwise ``failed`` with a short safe code.

Security notes:
- Raw provider bodies, exception messages, API keys, and recipient addresses
  are never persisted or logged; only exception types and status codes.
- Title/body are HTML-escaped. Notification ``actions`` are never rendered.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from supabase import Client

from app.core.config import settings
from app.services.notifications import (
    DELIVERY_STATUS_FAILED,
    DELIVERY_STATUS_SENT,
    NotificationValidationError,
    create_email_delivery,
    get_notification_preferences,
    update_email_delivery,
)

logger = logging.getLogger(__name__)

RESEND_EMAILS_URL = "https://api.resend.com/emails"
_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)

RESULT_SENT = "sent"
RESULT_FAILED = "failed"
RESULT_SKIPPED = "skipped"
RESULT_ALREADY_SENT = "already_sent"

_MAX_SUBJECT_LENGTH = 150
_MAX_TITLE_LENGTH = 200
_MAX_BODY_LENGTH = 5000
_MAX_PROVIDER_MESSAGE_ID_LENGTH = 255
_MAX_EMAIL_LENGTH = 254

_EMAIL_PATTERN = re.compile(r"^[^\s@<>\"',;]+@[^\s@<>\"',;]+\.[^\s@<>\"',;]+$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# Short, safe error codes stored on failed deliveries.
ERR_MISSING_CONFIG = "missing_configuration"
ERR_TIMEOUT = "provider_timeout"
ERR_NETWORK = "network_error"
ERR_MALFORMED_RESPONSE = "malformed_response"
ERR_UNEXPECTED = "unexpected_error"


@dataclass(frozen=True)
class EmailSendResult:
    """Outcome of ``send_notification_email``.

    status: ``sent`` | ``failed`` | ``skipped`` | ``already_sent``
    delivery_id: delivery row ID (None when skipped before a row exists).
    error_code: safe code when ``failed``, else None.
    reason: short machine-readable reason (e.g. ``email_disabled``).
    provider_message_id: Resend message ID when ``sent``/``already_sent``.
    """

    status: str
    delivery_id: str | None = None
    error_code: str | None = None
    reason: str | None = None
    provider_message_id: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def validate_recipient_email(recipient_email: str) -> str:
    """Return the stripped recipient address or raise ``NotificationValidationError``.

    Public so other services (e.g. dispatch) can apply the exact same check.
    """
    if not isinstance(recipient_email, str):
        raise NotificationValidationError("recipient_email must be a string")
    cleaned = recipient_email.strip()
    if (
        not cleaned
        or len(cleaned) > _MAX_EMAIL_LENGTH
        or _CONTROL_CHARS.search(cleaned)
        or not _EMAIL_PATTERN.match(cleaned)
    ):
        raise NotificationValidationError("recipient_email is not a valid address")
    return cleaned


# Backward-compatible alias for the previous private name.
_validate_recipient = validate_recipient_email


def _validate_notification(notification: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return ``(notification_id, user_id, title, body)`` or raise."""
    if not isinstance(notification, dict):
        raise NotificationValidationError("notification must be a dictionary")

    notification_id = notification.get("id")
    user_id = notification.get("user_id")
    title = notification.get("title")
    body = notification.get("body")

    for name, value in (("id", notification_id), ("user_id", user_id)):
        if value is None or not str(value).strip():
            raise NotificationValidationError(f"notification {name} is required")
    if not isinstance(title, str) or not title.strip():
        raise NotificationValidationError("notification title is required")
    if body is not None and not isinstance(body, str):
        raise NotificationValidationError("notification body must be a string or None")

    return (
        str(notification_id).strip(),
        str(user_id).strip(),
        title.strip()[:_MAX_TITLE_LENGTH],
        (body or "").strip()[:_MAX_BODY_LENGTH],
    )


def _load_config() -> tuple[str, str, str]:
    api_key = (getattr(settings, "resend_api_key", "") or "").strip()
    from_email = (getattr(settings, "resend_from_email", "") or "").strip()
    base_url = (getattr(settings, "frontend_base_url", "") or "").strip()
    return api_key, from_email, base_url


def _safe_link(frontend_base_url: str) -> str | None:
    """Return the frontend base URL only if it is a well-formed, credential-free
    http(s) URL; otherwise None (the email then simply omits the link)."""
    if not isinstance(frontend_base_url, str):
        return None
    candidate = frontend_base_url.strip()
    if (
        not candidate
        or _CONTROL_CHARS.search(candidate)
        or any(ch.isspace() for ch in candidate)
        or "\\" in candidate
    ):
        return None

    try:
        parsed = urlparse(candidate)
        hostname = parsed.hostname
        _ = parsed.port  # raises ValueError for an invalid/out-of-range port
    except ValueError:
        return None

    if parsed.scheme not in ("http", "https"):
        return None
    if not hostname:
        return None
    # Reject embedded credentials, including a bare "@" in the authority.
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    # A base link should not carry parameters, query strings, or fragments.
    if parsed.params or parsed.query or parsed.fragment:
        return None

    return candidate.rstrip("/")


def _build_subject(title: str) -> str:
    subject = _CONTROL_CHARS.sub(" ", title).strip()
    return subject[:_MAX_SUBJECT_LENGTH] or "New notification"


def _build_content(title: str, body: str, link: str | None) -> tuple[str, str]:
    """Return ``(html_content, text_content)``; all dynamic text is escaped."""
    safe_title = html.escape(title)
    html_parts = [f"<h2>{safe_title}</h2>"]
    text_parts = [title]

    if body:
        safe_body = html.escape(body).replace("\r\n", "\n").replace("\n", "<br>")
        html_parts.append(f"<p>{safe_body}</p>")
        text_parts.append(body)

    if link:
        safe_link = html.escape(link, quote=True)
        html_parts.append(f'<p><a href="{safe_link}">Open SocialPulse AI</a></p>')
        text_parts.append(f"Open SocialPulse AI: {link}")

    return "\n".join(html_parts), "\n\n".join(text_parts)


def _post_to_resend(
    http_client: httpx.Client | None,
    api_key: str,
    payload: dict[str, Any],
    idempotency_key: str,
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Idempotency-Key": idempotency_key,
    }
    if http_client is not None:
        return http_client.post(
            RESEND_EMAILS_URL, json=payload, headers=headers, timeout=_HTTP_TIMEOUT
        )
    with httpx.Client(timeout=_HTTP_TIMEOUT) as owned_client:
        return owned_client.post(RESEND_EMAILS_URL, json=payload, headers=headers)


def _extract_message_id(response: httpx.Response) -> str | None:
    """Return the provider message ID from a 2xx response, or None if malformed."""
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    message_id = data.get("id")
    if not isinstance(message_id, str):
        return None
    message_id = message_id.strip()
    if not message_id or len(message_id) > _MAX_PROVIDER_MESSAGE_ID_LENGTH:
        return None
    return message_id


def _mark_failed(client: Client, delivery_id: str, error_code: str) -> EmailSendResult:
    # Database errors from this update are intentionally NOT swallowed.
    update_email_delivery(client, delivery_id, DELIVERY_STATUS_FAILED, error_code=error_code)
    logger.warning(
        "Notification email failed: delivery_id=%s error_code=%s",
        delivery_id,
        error_code,
    )
    return EmailSendResult(status=RESULT_FAILED, delivery_id=delivery_id, error_code=error_code)


def _build_idempotency_key(delivery_id: str, recorded_attempts: Any) -> str:
    """Deterministic Resend idempotency key for the next send attempt.

    ``attempts`` represents previously recorded delivery outcomes:
    ``create_email_delivery`` starts it at 0 and ``update_email_delivery``
    adds exactly 1 for every recorded outcome (pending/failed/sent). The send
    about to happen is therefore attempt ``attempts + 1``.

    Behavior of the current implementation:
    - If no outcome has been recorded since the last call (for example the
      process crashed before the result was saved), ``attempts`` is unchanged
      and the same key is reused, so Resend can de-duplicate the request.
    - After a recorded failure, ``attempts`` has advanced, so the retry uses
      a NEW key and is sent as a fresh request.

    Limitation: a timeout (or other ambiguous network failure) is recorded as
    a failure even though Resend may have accepted the email. The retry then
    uses a new key, so a duplicate email can be sent in that case. This is
    not prevented by the key scheme.

    A non-integer ``attempts`` is treated as 0, matching how
    ``update_email_delivery`` treats it.
    """
    if not isinstance(recorded_attempts, int) or isinstance(recorded_attempts, bool):
        recorded_attempts = 0
    attempt_number = max(recorded_attempts, 0) + 1
    return f"notification-email/{delivery_id}/attempt-{attempt_number}"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def send_notification_email(
    client: Client,
    notification: dict[str, Any],
    recipient_email: str,
    http_client: httpx.Client | None = None,
) -> EmailSendResult:
    """Send an email for ``notification`` via Resend and record the outcome.

    Args:
        client: Injected Supabase client.
        notification: Canonical notification row (needs ``id``, ``user_id``,
            ``title``; ``body`` optional). Never modified. ``actions`` ignored.
        recipient_email: Address supplied by the caller (not looked up here).
        http_client: Optional ``httpx.Client`` (for testing/connection reuse).

    Returns:
        ``EmailSendResult`` with status ``sent``, ``failed``, ``skipped``
        (email preference disabled) or ``already_sent`` (no resend).

    Raises:
        NotificationValidationError: invalid input, or delivery ownership mismatch.
        NotificationServiceError subclasses: database failures, including
            failures while recording the delivery status.
    """
    notification_id, user_id, title, body = _validate_notification(notification)
    recipient = validate_recipient_email(recipient_email)

    # 1. Preference gate: the in-app notification is untouched either way.
    preferences = get_notification_preferences(client, user_id)
    if preferences.get("email_enabled") is False:
        logger.info(
            "Notification email skipped: notification_id=%s reason=email_disabled",
            notification_id,
        )
        return EmailSendResult(status=RESULT_SKIPPED, reason="email_disabled")

    # 2. Idempotent delivery row (ownership verified by the service).
    delivery = create_email_delivery(client, notification_id, user_id)
    delivery_id = str(delivery["id"])

    # Sent deliveries are terminal and never resent. Any other status
    # (pending, failed) falls through and is retried.
    if delivery.get("status") == DELIVERY_STATUS_SENT:
        return EmailSendResult(
            status=RESULT_ALREADY_SENT,
            delivery_id=delivery_id,
            reason="already_sent",
            provider_message_id=delivery.get("provider_message_id"),
        )

    # 3. Configuration check: never claim a send without credentials.
    api_key, from_email, frontend_base_url = _load_config()
    if not api_key or not from_email:
        return _mark_failed(client, delivery_id, ERR_MISSING_CONFIG)

    # 4. Build and send.
    html_content, text_content = _build_content(title, body, _safe_link(frontend_base_url))
    payload = {
        "from": from_email,
        "to": [recipient],
        "subject": _build_subject(title),
        "html": html_content,
        "text": text_content,
    }
    # Known limitation: the key changes after any recorded failure. If a
    # timeout occurs after Resend accepted the email, the failure is recorded,
    # ``attempts`` advances, and the retry gets a new key, so a duplicate send
    # is possible. The key only de-duplicates retries made before an outcome
    # is recorded.
    idempotency_key = _build_idempotency_key(delivery_id, delivery.get("attempts"))

    try:
        response = _post_to_resend(http_client, api_key, payload, idempotency_key)
    except httpx.TimeoutException as exc:
        logger.error("Resend request failed: error_type=%s", type(exc).__name__)
        return _mark_failed(client, delivery_id, ERR_TIMEOUT)
    except httpx.RequestError as exc:
        logger.error("Resend request failed: error_type=%s", type(exc).__name__)
        return _mark_failed(client, delivery_id, ERR_NETWORK)

    # 5. Interpret the response without persisting or logging its body.
    if not 200 <= response.status_code < 300:
        return _mark_failed(client, delivery_id, f"http_{response.status_code}")

    message_id = _extract_message_id(response)
    if message_id is None:
        return _mark_failed(client, delivery_id, ERR_MALFORMED_RESPONSE)

    # Database errors here propagate: the email was accepted by Resend but the
    # status could not be recorded, which callers must be able to see.
    update_email_delivery(
        client,
        delivery_id,
        DELIVERY_STATUS_SENT,
        provider_message_id=message_id,
    )

    logger.info("Notification email sent: delivery_id=%s", delivery_id)
    return EmailSendResult(
        status=RESULT_SENT, delivery_id=delivery_id, provider_message_id=message_id
    )
