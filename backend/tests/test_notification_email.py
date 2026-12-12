"""Tests for ``app.services.notification_email`` (no network, no Supabase)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.services import notification_email as svc
from app.services.notification_email import EmailSendResult
from app.services.notifications import NotificationValidationError

NOTIFICATION_ID = "11111111-1111-1111-1111-111111111111"
USER_ID = "22222222-2222-2222-2222-222222222222"
DELIVERY_ID = "33333333-3333-3333-3333-333333333333"
RECIPIENT = "user@example.com"
FAKE_CLIENT = object()  # injected Supabase client placeholder; never used directly


# ---------------------------------------------------------------------------
# Fakes and fixtures
# ---------------------------------------------------------------------------
class FakeHttpClient:
    """Lightweight stand-in for ``httpx.Client`` recording every POST."""

    def __init__(self, response: httpx.Response | None = None, exc: Exception | None = None):
        self._response = response
        self._exc = exc
        self.requests: list[dict[str, Any]] = []

    def post(self, url: str, json: Any = None, headers: Any = None, timeout: Any = None):
        self.requests.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if self._exc is not None:
            raise self._exc
        assert self._response is not None
        return self._response


def _response(status: int = 200, body: Any = None, raw: bytes | None = None) -> httpx.Response:
    request = httpx.Request("POST", svc.RESEND_EMAILS_URL)
    if raw is not None:
        return httpx.Response(status, content=raw, request=request)
    if body is None:
        body = {"id": "msg_abc123"}
    return httpx.Response(status, content=json.dumps(body).encode(), request=request)


def _ok_http() -> FakeHttpClient:
    return FakeHttpClient(response=_response())


@pytest.fixture
def state(monkeypatch) -> SimpleNamespace:
    """Patch the three notification-service functions and settings."""
    st = SimpleNamespace(
        preferences={"email_enabled": True, "in_app_enabled": True},
        delivery={
            "id": DELIVERY_ID,
            "notification_id": NOTIFICATION_ID,
            "user_id": USER_ID,
            "status": "pending",
            "attempts": 0,
            "provider_message_id": None,
        },
        pref_calls=[],
        create_calls=[],
        update_calls=[],
        update_error=None,
    )

    def fake_get_prefs(client, user_id):
        st.pref_calls.append((client, user_id))
        return st.preferences

    def fake_create(client, notification_id, user_id):
        st.create_calls.append((client, notification_id, user_id))
        return dict(st.delivery)

    def fake_update(client, delivery_id, status, error_code=None, provider_message_id=None):
        st.update_calls.append(
            {
                "client": client,
                "delivery_id": delivery_id,
                "status": status,
                "error_code": error_code,
                "provider_message_id": provider_message_id,
            }
        )
        if st.update_error is not None:
            raise st.update_error
        return {"id": delivery_id, "status": status}

    monkeypatch.setattr(svc, "get_notification_preferences", fake_get_prefs)
    monkeypatch.setattr(svc, "create_email_delivery", fake_create)
    monkeypatch.setattr(svc, "update_email_delivery", fake_update)
    monkeypatch.setattr(
        svc,
        "settings",
        SimpleNamespace(
            resend_api_key="re_test_key",
            resend_from_email="SocialPulse <noreply@example.com>",
            frontend_base_url="https://app.example.com",
        ),
    )
    return st


def _notification(**overrides: Any) -> dict[str, Any]:
    note = {
        "id": NOTIFICATION_ID,
        "user_id": USER_ID,
        "title": "Post published",
        "body": "Your post is live",
        "actions": [],
    }
    note.update(overrides)
    return note


def _set_settings(monkeypatch, **values: str) -> None:
    base = {
        "resend_api_key": "re_test_key",
        "resend_from_email": "SocialPulse <noreply@example.com>",
        "frontend_base_url": "https://app.example.com",
    }
    base.update(values)
    monkeypatch.setattr(svc, "settings", SimpleNamespace(**base))


# ---------------------------------------------------------------------------
# Preference gate
# ---------------------------------------------------------------------------
def test_disabled_preference_skips_without_request_or_delivery(state):
    state.preferences = {"email_enabled": False}
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result == EmailSendResult(status="skipped", reason="email_disabled")
    assert result.delivery_id is None
    assert http.requests == []
    assert state.create_calls == []
    assert state.update_calls == []


def test_preference_lookup_uses_injected_client_and_user(state):
    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, _ok_http())

    assert state.pref_calls == [(FAKE_CLIENT, USER_ID)]
    assert state.create_calls == [(FAKE_CLIENT, NOTIFICATION_ID, USER_ID)]


# ---------------------------------------------------------------------------
# Successful send
# ---------------------------------------------------------------------------
def test_successful_send_marks_sent_with_provider_message_id(state):
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "sent"
    assert result.delivery_id == DELIVERY_ID
    assert result.provider_message_id == "msg_abc123"
    assert result.error_code is None
    assert state.update_calls == [
        {
            "client": FAKE_CLIENT,
            "delivery_id": DELIVERY_ID,
            "status": "sent",
            "error_code": None,
            "provider_message_id": "msg_abc123",
        }
    ]


def test_request_shape_auth_and_idempotency_key(state):
    http = _ok_http()

    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert len(http.requests) == 1
    req = http.requests[0]
    assert req["url"] == "https://api.resend.com/emails"
    assert req["headers"]["Authorization"] == "Bearer re_test_key"
    assert req["headers"]["Idempotency-Key"] == f"notification-email/{DELIVERY_ID}/attempt-1"
    assert req["timeout"] is not None
    payload = req["json"]
    assert payload["from"] == "SocialPulse <noreply@example.com>"
    assert payload["to"] == [RECIPIENT]
    assert payload["subject"] == "Post published"
    assert "Post published" in payload["html"]
    assert "Your post is live" in payload["text"]
    assert "https://app.example.com" in payload["html"]


def test_idempotency_key_advances_with_recorded_attempts(state):
    state.delivery["attempts"] = 2
    state.delivery["status"] = "failed"
    http = _ok_http()

    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    key = http.requests[0]["headers"]["Idempotency-Key"]
    assert key == f"notification-email/{DELIVERY_ID}/attempt-3"


def test_idempotency_key_is_deterministic_for_same_state(state):
    first, second = _ok_http(), _ok_http()

    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, first)
    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, second)

    assert (
        first.requests[0]["headers"]["Idempotency-Key"]
        == second.requests[0]["headers"]["Idempotency-Key"]
    )


@pytest.mark.parametrize("attempts", [None, "3", True, -5])
def test_idempotency_key_handles_non_integer_attempts(attempts):
    key = svc._build_idempotency_key(DELIVERY_ID, attempts)
    assert key == f"notification-email/{DELIVERY_ID}/attempt-1"


def test_notification_record_is_not_modified(state):
    note = _notification(actions=[{"label": "x"}])
    snapshot = json.loads(json.dumps(note))

    svc.send_notification_email(FAKE_CLIENT, note, RECIPIENT, _ok_http())

    assert note == snapshot


# ---------------------------------------------------------------------------
# Already sent / retries
# ---------------------------------------------------------------------------
def test_already_sent_is_not_resent(state):
    state.delivery.update(status="sent", attempts=1, provider_message_id="msg_old")
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "already_sent"
    assert result.reason == "already_sent"
    assert result.delivery_id == DELIVERY_ID
    assert result.provider_message_id == "msg_old"
    assert http.requests == []
    assert state.update_calls == []


def test_already_sent_skips_even_when_config_missing(state, monkeypatch):
    _set_settings(monkeypatch, resend_api_key="")
    state.delivery["status"] = "sent"
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "already_sent"
    assert http.requests == []
    assert state.update_calls == []


@pytest.mark.parametrize("status", ["failed", "pending"])
def test_failed_and_pending_deliveries_are_retried(state, status):
    state.delivery.update(status=status, attempts=1)
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "sent"
    assert len(http.requests) == 1
    assert state.update_calls[-1]["status"] == "sent"


# ---------------------------------------------------------------------------
# Failures recorded as safe error codes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("missing", ["resend_api_key", "resend_from_email"])
def test_missing_configuration_marks_failed_without_request(state, monkeypatch, missing):
    _set_settings(monkeypatch, **{missing: ""})
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "failed"
    assert result.error_code == svc.ERR_MISSING_CONFIG
    assert http.requests == []
    assert len(state.update_calls) == 1
    assert state.update_calls[0]["status"] == "failed"
    assert state.update_calls[0]["error_code"] == "missing_configuration"
    assert all(c["status"] != "sent" for c in state.update_calls)


def test_whitespace_only_configuration_is_treated_as_missing(state, monkeypatch):
    _set_settings(monkeypatch, resend_api_key="   ")
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "failed"
    assert result.error_code == svc.ERR_MISSING_CONFIG
    assert http.requests == []


def test_timeout_marks_failed_with_safe_code(state):
    http = FakeHttpClient(exc=httpx.ReadTimeout("secret detail user@example.com"))

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "failed"
    assert result.error_code == "provider_timeout"
    assert state.update_calls[-1]["status"] == "failed"
    assert state.update_calls[-1]["error_code"] == "provider_timeout"
    assert "secret" not in repr(state.update_calls)
    assert RECIPIENT not in repr(state.update_calls)


def test_network_error_marks_failed_with_safe_code(state):
    http = FakeHttpClient(exc=httpx.ConnectError("dns failure re_test_key"))

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "failed"
    assert result.error_code == "network_error"
    assert state.update_calls[-1]["error_code"] == "network_error"
    assert "re_test_key" not in repr(state.update_calls)


def test_programming_errors_are_not_swallowed(state):
    http = FakeHttpClient(exc=RuntimeError("bug"))

    with pytest.raises(RuntimeError):
        svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert state.update_calls == []


@pytest.mark.parametrize("status_code", [400, 401, 422, 429, 500, 503])
def test_non_2xx_response_marks_failed_without_body(state, status_code):
    http = FakeHttpClient(
        response=_response(status_code, {"message": "leak user@example.com", "id": "msg_x"})
    )

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "failed"
    assert result.error_code == f"http_{status_code}"
    assert result.provider_message_id is None
    assert state.update_calls[-1]["status"] == "failed"
    assert state.update_calls[-1]["error_code"] == f"http_{status_code}"
    assert state.update_calls[-1]["provider_message_id"] is None
    assert "leak" not in repr(state.update_calls)


@pytest.mark.parametrize(
    "response",
    [
        _response(200, raw=b"not json"),
        _response(200, raw=b""),
        _response(200, body=["id"]),
        _response(200, body={}),
        _response(200, body={"id": 123}),
        _response(200, body={"id": "   "}),
        _response(200, body={"id": "x" * 256}),
    ],
)
def test_malformed_success_response_marks_failed(state, response):
    result = svc.send_notification_email(
        FAKE_CLIENT, _notification(), RECIPIENT, FakeHttpClient(response=response)
    )

    assert result.status == "failed"
    assert result.error_code == "malformed_response"
    assert [c["status"] for c in state.update_calls] == ["failed"]
    assert state.update_calls[0]["error_code"] == "malformed_response"


def test_error_codes_only_use_safe_characters(state):
    for exc in (httpx.ReadTimeout("t"), httpx.ConnectError("c")):
        state.update_calls.clear()
        svc.send_notification_email(
            FAKE_CLIENT, _notification(), RECIPIENT, FakeHttpClient(exc=exc)
        )
        code = state.update_calls[-1]["error_code"]
        assert code and all(ch.isalnum() or ch in "_.-:" for ch in code)


# ---------------------------------------------------------------------------
# Database errors are not hidden
# ---------------------------------------------------------------------------
def test_status_update_failure_after_success_propagates(state):
    state.update_error = RuntimeError("db down")

    with pytest.raises(RuntimeError):
        svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, _ok_http())


def test_failed_status_update_failure_propagates(state):
    state.update_error = RuntimeError("db down")
    http = FakeHttpClient(exc=httpx.ConnectError("x"))

    with pytest.raises(RuntimeError):
        svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)


# ---------------------------------------------------------------------------
# Content: escaping, actions, links
# ---------------------------------------------------------------------------
def test_title_and_body_are_html_escaped(state):
    note = _notification(
        title='<script>alert("x")</script> & co',
        body="<img src=x onerror=alert(1)>\nline2 <b>bold</b>",
    )
    http = _ok_http()

    svc.send_notification_email(FAKE_CLIENT, note, RECIPIENT, http)

    payload = http.requests[0]["json"]
    html_content = payload["html"]
    assert "<script>" not in html_content
    assert "<img" not in html_content
    assert "<b>" not in html_content
    assert "&lt;script&gt;" in html_content
    assert "&amp; co" in html_content
    assert "&lt;img src=x onerror=alert(1)&gt;" in html_content
    assert "<br>" in html_content  # newline converted after escaping
    # Plain-text part keeps original text (not HTML-rendered).
    assert "<b>bold</b>" in payload["text"]


def test_actions_are_ignored_and_never_rendered(state):
    note = _notification(
        actions=[
            {"label": "Click", "url": "https://evil.example/phish", "html": "<b>x</b>"},
            {"href": "javascript:alert(1)"},
        ]
    )
    http = _ok_http()

    svc.send_notification_email(FAKE_CLIENT, note, RECIPIENT, http)

    payload = http.requests[0]["json"]
    combined = payload["html"] + payload["text"] + payload["subject"]
    assert "evil.example" not in combined
    assert "javascript:" not in combined
    assert "Click" not in combined


def test_notification_without_body_still_sends(state):
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(body=None), RECIPIENT, http)

    assert result.status == "sent"
    assert "<p>None</p>" not in http.requests[0]["json"]["html"]


def test_subject_strips_control_characters_and_is_truncated(state):
    http = _ok_http()
    title = "Hello\r\nBcc: attacker@example.com " + "x" * 400

    svc.send_notification_email(FAKE_CLIENT, _notification(title=title), RECIPIENT, http)

    subject = http.requests[0]["json"]["subject"]
    assert "\r" not in subject and "\n" not in subject
    assert len(subject) <= svc._MAX_SUBJECT_LENGTH


def test_safe_frontend_url_is_included_as_link(state, monkeypatch):
    _set_settings(monkeypatch, frontend_base_url="https://app.example.com/")
    http = _ok_http()

    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    payload = http.requests[0]["json"]
    assert 'href="https://app.example.com"' in payload["html"]
    assert "https://app.example.com" in payload["text"]


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "javascript:alert(1)",
        "ftp://app.example.com",
        "data:text/html,<script>x</script>",
        "https://user:pass@app.example.com",
        "https://user@app.example.com",
        "https://@app.example.com",
        "//app.example.com",
        "https://",
        "https://app.example.com:99999",
        "https://app.example.com/a b",
        "https://app.example.com\\evil",
        "https://app.example.com?x=1",
        "https://app.example.com#frag",
        "https://app.example.com/\x00",
        "",
    ],
)
def test_unsafe_frontend_url_omits_link_but_still_sends(state, monkeypatch, unsafe_url):
    _set_settings(monkeypatch, frontend_base_url=unsafe_url)
    http = _ok_http()

    result = svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert result.status == "sent"
    payload = http.requests[0]["json"]
    assert "<a " not in payload["html"]
    assert "href" not in payload["html"]
    assert "Open SocialPulse AI" not in payload["text"]


def test_safe_link_helper_accepts_plain_http_and_https():
    assert svc._safe_link("http://localhost:3000") == "http://localhost:3000"
    assert svc._safe_link("https://app.example.com/") == "https://app.example.com"
    assert svc._safe_link(None) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_recipient",
    [
        "",
        "   ",
        "not-an-email",
        "missing@tld",
        "two@@example.com",
        "a b@example.com",
        "user@example.com\r\nBcc: x@example.com",
        "<user@example.com>",
        "a@example.com,b@example.com",
        "x" * 250 + "@example.com",
        None,
        123,
    ],
)
def test_invalid_recipient_is_rejected_before_any_work(state, bad_recipient):
    http = _ok_http()

    with pytest.raises(NotificationValidationError):
        svc.send_notification_email(FAKE_CLIENT, _notification(), bad_recipient, http)

    assert http.requests == []
    assert state.pref_calls == []
    assert state.create_calls == []
    assert state.update_calls == []


@pytest.mark.parametrize(
    "bad_notification",
    [
        None,
        "not-a-dict",
        [],
        {},
        {"user_id": USER_ID, "title": "t"},  # missing id
        {"id": NOTIFICATION_ID, "title": "t"},  # missing user_id
        {"id": "  ", "user_id": USER_ID, "title": "t"},
        {"id": NOTIFICATION_ID, "user_id": "  ", "title": "t"},
        {"id": NOTIFICATION_ID, "user_id": USER_ID},  # missing title
        {"id": NOTIFICATION_ID, "user_id": USER_ID, "title": "   "},
        {"id": NOTIFICATION_ID, "user_id": USER_ID, "title": 5},
        {"id": NOTIFICATION_ID, "user_id": USER_ID, "title": "t", "body": 5},
    ],
)
def test_invalid_notification_is_rejected_before_any_work(state, bad_notification):
    http = _ok_http()

    with pytest.raises(NotificationValidationError):
        svc.send_notification_email(FAKE_CLIENT, bad_notification, RECIPIENT, http)

    assert http.requests == []
    assert state.pref_calls == []
    assert state.create_calls == []
    assert state.update_calls == []


def test_recipient_is_stripped_before_sending(state):
    http = _ok_http()

    svc.send_notification_email(FAKE_CLIENT, _notification(), f"  {RECIPIENT}  ", http)

    assert http.requests[0]["json"]["to"] == [RECIPIENT]


def test_ownership_mismatch_from_delivery_service_propagates(state, monkeypatch):
    def reject(client, notification_id, user_id):
        raise NotificationValidationError("Notification does not belong to the user")

    monkeypatch.setattr(svc, "create_email_delivery", reject)
    http = _ok_http()

    with pytest.raises(NotificationValidationError):
        svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert http.requests == []
    assert state.update_calls == []


# ---------------------------------------------------------------------------
# Logging safety
# ---------------------------------------------------------------------------
def test_logs_do_not_contain_recipient_or_api_key(state, caplog):
    caplog.set_level("DEBUG", logger=svc.logger.name)
    http = FakeHttpClient(exc=httpx.ConnectError(f"boom {RECIPIENT} re_test_key"))

    svc.send_notification_email(FAKE_CLIENT, _notification(), RECIPIENT, http)

    assert RECIPIENT not in caplog.text
    assert "re_test_key" not in caplog.text
    assert "boom" not in caplog.text
    assert "ConnectError" in caplog.text
