import asyncio
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException, Response

from app.api.v1 import youtube_oauth as oauth_api
from app.core import auth
from app.core.auth import (
    WorkspaceMembershipCheckError,
    require_workspace,
    verify_workspace_membership,
)
from app.core.config import settings
from app.services.oauth_state import ConsumedOAuthState
from app.services.youtube_oauth import GoogleTokens, YouTubeChannel

USER_ID = "11111111-1111-1111-1111-111111111111"
WORKSPACE_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def _supabase_settings(monkeypatch):
    monkeypatch.setattr(settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_role_key", "test-service-key")


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


# --- verify_workspace_membership ---------------------------------------------


def test_member_is_verified_with_both_columns_and_service_key(monkeypatch):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        seen["headers"] = request.headers
        return httpx.Response(200, json=[{"role": "owner"}])

    _mock_http(monkeypatch, handler)

    assert asyncio.run(verify_workspace_membership(USER_ID, WORKSPACE_ID)) is True
    assert seen["path"] == "/rest/v1/workspace_members"
    assert seen["params"]["workspace_id"] == f"eq.{WORKSPACE_ID}"
    assert seen["params"]["user_id"] == f"eq.{USER_ID}"
    assert seen["headers"]["apikey"] == "test-service-key"
    assert seen["headers"]["authorization"] == "Bearer test-service-key"


def test_revoked_membership_returns_false(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(200, json=[]))

    assert asyncio.run(verify_workspace_membership(USER_ID, WORKSPACE_ID)) is False


def test_network_failure_raises_check_error_not_false(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("boom")

    _mock_http(monkeypatch, handler)

    with pytest.raises(WorkspaceMembershipCheckError):
        asyncio.run(verify_workspace_membership(USER_ID, WORKSPACE_ID))


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_supabase_error_status_raises_check_error(monkeypatch, status):
    _mock_http(monkeypatch, lambda request: httpx.Response(status, json={"message": "x"}))

    with pytest.raises(WorkspaceMembershipCheckError):
        asyncio.run(verify_workspace_membership(USER_ID, WORKSPACE_ID))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"<html>"),
        httpx.Response(200, json={"not": "a list"}),
    ],
)
def test_malformed_response_raises_check_error(monkeypatch, response):
    _mock_http(monkeypatch, lambda request: response)

    with pytest.raises(WorkspaceMembershipCheckError):
        asyncio.run(verify_workspace_membership(USER_ID, WORKSPACE_ID))


def test_missing_supabase_configuration_raises_check_error(monkeypatch):
    monkeypatch.setattr(settings, "supabase_service_role_key", "")

    with pytest.raises(WorkspaceMembershipCheckError):
        asyncio.run(verify_workspace_membership(USER_ID, WORKSPACE_ID))


# --- require_workspace reuses the shared check -------------------------------


def test_require_workspace_returns_workspace_id_for_member(monkeypatch):
    seen = {}

    async def fake_verify(user_id, workspace_id):
        seen["args"] = (user_id, workspace_id)
        return True

    monkeypatch.setattr(auth, "verify_workspace_membership", fake_verify)

    result = asyncio.run(
        require_workspace(workspace_id=UUID(WORKSPACE_ID), current_user={"id": USER_ID})
    )

    assert result == UUID(WORKSPACE_ID)
    assert seen["args"] == (USER_ID, WORKSPACE_ID)


def test_require_workspace_returns_403_for_non_member(monkeypatch):
    async def fake_verify(user_id, workspace_id):
        return False

    monkeypatch.setattr(auth, "verify_workspace_membership", fake_verify)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            require_workspace(workspace_id=UUID(WORKSPACE_ID), current_user={"id": USER_ID})
        )

    assert exc_info.value.status_code == 403


def test_require_workspace_returns_503_when_check_unavailable(monkeypatch):
    async def fake_verify(user_id, workspace_id):
        raise WorkspaceMembershipCheckError("down")

    monkeypatch.setattr(auth, "verify_workspace_membership", fake_verify)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            require_workspace(workspace_id=UUID(WORKSPACE_ID), current_user={"id": USER_ID})
        )

    assert exc_info.value.status_code == 503


# --- callback revalidation ----------------------------------------------------


class _CallbackHarness:
    """Patches the callback's collaborators and records the order of calls."""

    def __init__(self, monkeypatch, *, membership, role="owner"):
        self.events: list[str] = []
        self.membership_args: tuple | None = None
        consumed = ConsumedOAuthState(
            user_id=USER_ID,
            workspace_id=WORKSPACE_ID,
            code_verifier="test-verifier",
        )

        async def fake_consume(state):
            self.events.append("consume")
            return consumed

        async def fake_verify(user_id, workspace_id):
            self.events.append("verify")
            self.membership_args = (user_id, workspace_id)
            if isinstance(membership, Exception):
                raise membership
            return membership

        async def fake_role(user_id, workspace_id):
            return role

        async def fake_exchange(*, code, code_verifier):
            self.events.append("exchange")
            return GoogleTokens("access", "refresh", "2026-12-10T12:00:00+00:00")

        async def fake_channel(access_token):
            self.events.append("channel")
            return YouTubeChannel("UC123", "My Channel")

        async def fake_find(workspace_id, platform, platform_account_id):
            self.events.append("find")
            return "acct-1"

        async def fake_save(account_id, access, refresh, expires_at):
            self.events.append("save")

        monkeypatch.setattr(oauth_api, "_ensure_callback_ready", lambda: None)
        monkeypatch.setattr(oauth_api, "consume_oauth_state", fake_consume)
        monkeypatch.setattr(oauth_api, "verify_workspace_membership", fake_verify)
        monkeypatch.setattr(oauth_api, "get_workspace_member_role", fake_role)
        monkeypatch.setattr(oauth_api, "exchange_code_for_tokens", fake_exchange)
        monkeypatch.setattr(oauth_api, "fetch_youtube_channel", fake_channel)
        monkeypatch.setattr(oauth_api, "find_social_account_id", fake_find)
        monkeypatch.setattr(oauth_api, "save_tokens", fake_save)

    def call(self, **overrides):
        kwargs = {"response": Response(), "code": "auth-code", "state": "state", "error": None}
        kwargs.update(overrides)
        return asyncio.run(oauth_api.youtube_oauth_callback(**kwargs))


def test_callback_with_valid_membership_checks_before_exchange(monkeypatch):
    harness = _CallbackHarness(monkeypatch, membership=True)

    result = harness.call()

    assert result.status == "connected"
    assert harness.membership_args == (USER_ID, WORKSPACE_ID)
    assert harness.events == ["consume", "verify", "exchange", "channel", "find", "save"]


def test_callback_rejects_revoked_membership_before_exchange(monkeypatch):
    harness = _CallbackHarness(monkeypatch, membership=False)

    with pytest.raises(HTTPException) as exc_info:
        harness.call()

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Not a member of this workspace"
    assert exc_info.value.headers == {"Cache-Control": "no-store"}
    # The state was consumed, but the code was never exchanged and nothing stored.
    assert harness.events == ["consume", "verify"]


def test_callback_returns_503_when_membership_check_unavailable(monkeypatch):
    harness = _CallbackHarness(
        monkeypatch,
        membership=WorkspaceMembershipCheckError("supabase down"),
    )

    with pytest.raises(HTTPException) as exc_info:
        harness.call()

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Could not verify workspace access"
    assert exc_info.value.headers == {"Cache-Control": "no-store"}
    assert harness.events == ["consume", "verify"]


def test_callback_skips_membership_check_when_google_reports_error(monkeypatch):
    harness = _CallbackHarness(monkeypatch, membership=True)

    with pytest.raises(HTTPException) as exc_info:
        harness.call(error="access_denied", code=None)

    assert exc_info.value.status_code == 400
    assert harness.events == ["consume"]


def test_callback_rejects_lowered_role_before_exchange(monkeypatch):
    harness = _CallbackHarness(monkeypatch, membership=True, role="member")

    with pytest.raises(HTTPException) as exc_info:
        harness.call()

    assert exc_info.value.status_code == 403
    assert harness.events == ["consume", "verify"]
