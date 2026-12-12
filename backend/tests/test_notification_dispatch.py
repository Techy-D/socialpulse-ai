"""Tests for ``app.services.notification_dispatch`` (no network, no Supabase)."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import notification_dispatch as svc
from app.services.notification_email import EmailSendResult
from app.services.notifications import (
    NotificationDatabaseError,
    NotificationValidationError,
)

USER_ID = "22222222-2222-2222-2222-222222222222"
WORKSPACE_ID = "44444444-4444-4444-4444-444444444444"
NOTIFICATION_ID = "11111111-1111-1111-1111-111111111111"
EMAIL = "user@example.com"
FAKE_CLIENT = object()


@pytest.fixture
def calls(monkeypatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "create": [],
        "send": [],
        "send_result": EmailSendResult(
            status="sent", delivery_id="d1", provider_message_id="msg_1"
        ),
        "send_error": None,
        "create_error": None,
    }

    def fake_create(client, workspace_id, user_id, type, title, **kwargs):
        state["create"].append(
            {
                "client": client,
                "workspace_id": workspace_id,
                "user_id": user_id,
                "type": type,
                "title": title,
                **kwargs,
            }
        )
        if state["create_error"] is not None:
            raise state["create_error"]
        return {
            "id": NOTIFICATION_ID,
            "workspace_id": workspace_id,
            "user_id": user_id,
            "type": type,
            "title": title,
            **kwargs,
        }

    def fake_send(client, notification, recipient_email, http_client=None):
        state["send"].append(
            {"client": client, "notification": notification, "to": recipient_email}
        )
        if state["send_error"] is not None:
            raise state["send_error"]
        return state["send_result"]

    monkeypatch.setattr(svc, "create_notification", fake_create)
    monkeypatch.setattr(svc, "send_notification_email", fake_send)
    return state


def _user(**overrides: Any) -> dict[str, Any]:
    user = {"id": USER_ID, "email": EMAIL}
    user.update(overrides)
    return user


def _dispatch(user: dict[str, Any], **kwargs: Any) -> svc.DispatchResult:
    return svc.dispatch_notification(
        FAKE_CLIENT, user, WORKSPACE_ID, "post_published", "Post published", **kwargs
    )


def test_successful_dispatch_creates_then_sends_to_user_email(calls):
    result = _dispatch(_user(), body="Live", entity_type="post", entity_id="p1", actions=[{"a": 1}])

    assert result.notification["id"] == NOTIFICATION_ID
    assert result.email_attempted is True
    assert result.email.status == "sent"
    assert result.email_skipped_reason is None
    assert calls["create"][0]["client"] is FAKE_CLIENT
    assert calls["create"][0]["user_id"] == USER_ID
    assert calls["create"][0]["body"] == "Live"
    assert calls["create"][0]["entity_type"] == "post"
    assert calls["create"][0]["actions"] == [{"a": 1}]
    assert calls["send"][0]["to"] == EMAIL
    assert calls["send"][0]["notification"]["id"] == NOTIFICATION_ID


def test_recipient_is_stripped_authenticated_email(calls):
    _dispatch(_user(email=f"  {EMAIL}  "))
    assert calls["send"][0]["to"] == EMAIL


def test_function_accepts_no_recipient_argument(calls):
    with pytest.raises(TypeError):
        svc.dispatch_notification(  # type: ignore[call-arg]
            FAKE_CLIENT,
            _user(),
            WORKSPACE_ID,
            "t",
            "T",
            recipient_email="attacker@example.com",
        )
    assert calls["create"] == [] and calls["send"] == []


@pytest.mark.parametrize("email", [None, "", "   ", 123, ["a@b.co"]])
def test_missing_email_keeps_notification_and_skips_email(calls, email):
    user = _user(email=email)
    result = _dispatch(user)

    assert result.notification["id"] == NOTIFICATION_ID
    assert result.email is None
    assert result.email_attempted is False
    assert result.email_skipped_reason == "missing_email"
    assert len(calls["create"]) == 1
    assert calls["send"] == []


def test_absent_email_key_skips_email(calls):
    result = _dispatch({"id": USER_ID})
    assert result.email_skipped_reason == "missing_email"
    assert calls["send"] == []


def test_invalid_email_keeps_notification_and_skips_email(calls):
    result = _dispatch(_user(email="not-an-email"))

    assert result.email_attempted is False
    assert result.email_skipped_reason == "invalid_email"
    assert len(calls["create"]) == 1
    assert calls["send"] == []


def test_email_disabled_is_reported_as_skipped_by_email_service(calls):
    calls["send_result"] = EmailSendResult(status="skipped", reason="email_disabled")

    result = _dispatch(_user())

    assert result.notification["id"] == NOTIFICATION_ID
    assert result.email_attempted is True
    assert result.email.status == "skipped"
    assert result.email.reason == "email_disabled"
    assert len(calls["create"]) == 1  # notification still persisted


def test_failed_email_is_reported_not_claimed_as_sent(calls):
    calls["send_result"] = EmailSendResult(status="failed", delivery_id="d1", error_code="http_422")

    result = _dispatch(_user())

    assert result.email.status == "failed"
    assert result.email.error_code == "http_422"
    assert result.email.provider_message_id is None
    assert result.notification["id"] == NOTIFICATION_ID


def test_notification_creation_failure_propagates_and_sends_nothing(calls):
    calls["create_error"] = NotificationDatabaseError("db")

    with pytest.raises(NotificationDatabaseError):
        _dispatch(_user())

    assert calls["send"] == []


def test_email_service_database_error_propagates(calls):
    calls["send_error"] = NotificationDatabaseError("db")

    with pytest.raises(NotificationDatabaseError):
        _dispatch(_user())

    assert len(calls["create"]) == 1  # canonical record already persisted


@pytest.mark.parametrize("user", [None, "x", [], {}, {"id": None}, {"id": "  "}, {"email": EMAIL}])
def test_invalid_authenticated_user_is_rejected_before_any_work(calls, user):
    with pytest.raises(NotificationValidationError):
        _dispatch(user)

    assert calls["create"] == []
    assert calls["send"] == []


def test_invalid_notification_fields_from_service_propagate(calls):
    calls["create_error"] = NotificationValidationError("bad title")

    with pytest.raises(NotificationValidationError):
        _dispatch(_user())

    assert calls["send"] == []
