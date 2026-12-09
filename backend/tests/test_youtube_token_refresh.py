import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app.core.config import settings
from app.services import youtube_tokens
from app.services.youtube_oauth import (
    GoogleTokens,
    YouTubeOAuthError,
    YouTubeReauthorizationRequiredError,
    refresh_access_token,
)

SCOPE = "https://www.googleapis.com/auth/youtube.readonly"


@pytest.fixture(autouse=True)
def _oauth_settings(monkeypatch):
    monkeypatch.setattr(settings, "google_oauth_client_id", "test-client-id")
    monkeypatch.setattr(settings, "google_oauth_client_secret", "test-client-secret")
    monkeypatch.setattr(settings, "google_oauth_redirect_uri", "http://localhost/callback")


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def _valid(**overrides):
    payload = {
        "access_token": "new-access",
        "expires_in": 3599,
        "token_type": "Bearer",
        "scope": SCOPE,
    }
    payload.update(overrides)
    return payload


def test_refresh_returns_validated_tokens(monkeypatch):
    seen = {}

    def handler(request):
        seen["form"] = parse_qs(request.content.decode())
        return httpx.Response(200, json=_valid())

    _mock_http(monkeypatch, handler)
    tokens = asyncio.run(refresh_access_token("stored-refresh"))

    assert tokens.access_token == "new-access"
    assert tokens.refresh_token is None
    assert isinstance(tokens.expires_at, str)
    assert seen["form"]["grant_type"] == ["refresh_token"]
    assert seen["form"]["refresh_token"] == ["stored-refresh"]


def test_refresh_accepts_missing_scope_and_rotated_refresh_token(monkeypatch):
    payload = _valid(refresh_token="rotated")
    del payload["scope"]
    _mock_http(monkeypatch, lambda request: httpx.Response(200, json=payload))

    tokens = asyncio.run(refresh_access_token("stored-refresh"))

    assert tokens.refresh_token == "rotated"


@pytest.mark.parametrize(
    "payload",
    [
        {k: v for k, v in _valid().items() if k != "access_token"},
        _valid(access_token=""),
        _valid(refresh_token=123),
        _valid(expires_in=True),
        _valid(expires_in=0),
        _valid(expires_in=-5),
        _valid(expires_in="3600"),
        _valid(expires_in=None),
        # Too large for a float: math.isfinite() raises OverflowError.
        _valid(expires_in=10**400),
        # Fits a float but overflows timedelta / datetime arithmetic.
        _valid(expires_in=10**20),
        _valid(expires_in=1e308),
        _valid(token_type="mac"),
        _valid(token_type=None),
        _valid(scope="https://www.googleapis.com/auth/other"),
        _valid(scope=123),
        _valid(scope=""),
    ],
)
def test_refresh_rejects_malformed_responses(monkeypatch, payload):
    _mock_http(monkeypatch, lambda request: httpx.Response(200, json=payload))

    with pytest.raises(YouTubeOAuthError):
        asyncio.run(refresh_access_token("stored-refresh"))


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity"])
def test_refresh_rejects_non_finite_expiry(monkeypatch, literal):
    raw = b'{"access_token":"a","token_type":"Bearer","expires_in":' + literal + b"}"
    _mock_http(monkeypatch, lambda request: httpx.Response(200, content=raw))

    with pytest.raises(YouTubeOAuthError):
        asyncio.run(refresh_access_token("stored-refresh"))


def test_refresh_rejects_non_object_and_non_json_bodies(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(200, json=["not", "an", "object"]))
    with pytest.raises(YouTubeOAuthError):
        asyncio.run(refresh_access_token("stored-refresh"))

    _mock_http(monkeypatch, lambda request: httpx.Response(200, content=b"<html>"))
    with pytest.raises(YouTubeOAuthError):
        asyncio.run(refresh_access_token("stored-refresh"))


def test_invalid_grant_requires_reauthorization(monkeypatch):
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(400, json={"error": "invalid_grant"}),
    )

    with pytest.raises(YouTubeReauthorizationRequiredError):
        asyncio.run(refresh_access_token("stored-refresh"))


def test_other_http_errors_are_not_reauthorization(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(500, json={"error": "backend"}))

    with pytest.raises(YouTubeOAuthError) as exc_info:
        asyncio.run(refresh_access_token("stored-refresh"))
    assert not isinstance(exc_info.value, YouTubeReauthorizationRequiredError)


def test_network_error_is_controlled(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("boom")

    _mock_http(monkeypatch, handler)

    with pytest.raises(YouTubeOAuthError):
        asyncio.run(refresh_access_token("stored-refresh"))


def test_blank_refresh_token_is_rejected():
    with pytest.raises(YouTubeOAuthError):
        asyncio.run(refresh_access_token("   "))


def test_refresh_and_store_saves_new_access_and_preserves_refresh(monkeypatch):
    saved = {}

    async def fake_get(account_id):
        return {"access": "old", "refresh": "stored-refresh"}

    async def fake_refresh(refresh_token):
        assert refresh_token == "stored-refresh"
        return GoogleTokens("new-access", None, "2026-12-10T12:00:00+00:00")

    async def fake_save(account_id, access, refresh, expires_at):
        saved.update(account=account_id, access=access, refresh=refresh, expires_at=expires_at)

    monkeypatch.setattr(youtube_tokens, "get_tokens_for_adapter", fake_get)
    monkeypatch.setattr(youtube_tokens, "refresh_access_token", fake_refresh)
    monkeypatch.setattr(youtube_tokens, "save_tokens", fake_save)

    result = asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))

    assert result == "new-access"
    # None tells save_tokens() to keep the existing refresh token.
    assert saved == {
        "account": "acct-1",
        "access": "new-access",
        "refresh": None,
        "expires_at": "2026-12-10T12:00:00+00:00",
    }


def test_refresh_and_store_requires_reauthorization_without_refresh_token(monkeypatch):
    async def fake_get(account_id):
        return {"access": "old", "refresh": None}

    monkeypatch.setattr(youtube_tokens, "get_tokens_for_adapter", fake_get)

    with pytest.raises(YouTubeReauthorizationRequiredError):
        asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))


def test_refresh_and_store_requires_reauthorization_when_no_tokens(monkeypatch):
    async def fake_get(account_id):
        raise LookupError("No tokens stored for this account")

    monkeypatch.setattr(youtube_tokens, "get_tokens_for_adapter", fake_get)

    with pytest.raises(YouTubeReauthorizationRequiredError):
        asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))
