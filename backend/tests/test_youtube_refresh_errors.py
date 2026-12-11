"""Missing/revoked credentials and Google refresh failures: what is permanent, what is retried."""

import asyncio

import httpx
import pytest
from cryptography.fernet import InvalidToken
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import youtube_sync as sync_service
from app.services import youtube_tokens
from app.services.token_store import (
    SocialAccountNotFoundError,
    TokensNotStoredError,
    TokenStoreError,
    get_tokens_for_adapter,
)
from app.services.youtube_oauth import (
    YouTubeOAuthError,
    YouTubePermanentRefreshError,
    YouTubeReauthorizationRequiredError,
    YouTubeTransientRefreshError,
    refresh_access_token,
)
from app.services.youtube_sync import SyncJobError, classify_error


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_role_key", "test-service-key")
    monkeypatch.setattr(settings, "google_oauth_client_id", "client-id")
    monkeypatch.setattr(settings, "google_oauth_client_secret", "client-secret")
    monkeypatch.setattr(settings, "google_oauth_redirect_uri", "https://app.example/cb")


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


# --- the exception hierarchy this code relies on ----------------------------------


def test_hierarchy_is_what_the_classifier_assumes():
    # Verified, not assumed: the account-missing error is a RuntimeError, not a LookupError...
    assert issubclass(SocialAccountNotFoundError, TokenStoreError)
    assert issubclass(TokenStoreError, RuntimeError)
    assert not issubclass(SocialAccountNotFoundError, LookupError)
    # ...the missing-tokens error is a LookupError (older callers keep working) but nothing else...
    assert issubclass(TokensNotStoredError, LookupError)
    assert not issubclass(TokensNotStoredError, TokenStoreError)
    # ...and KeyError/IndexError are LookupErrors too, so LookupError alone is too broad a signal.
    assert issubclass(KeyError, LookupError) and issubclass(IndexError, LookupError)
    # The three refresh outcomes never overlap.
    refresh_errors = (
        YouTubeReauthorizationRequiredError,
        YouTubeTransientRefreshError,
        YouTubePermanentRefreshError,
    )
    for a in refresh_errors:
        assert issubclass(a, YouTubeOAuthError)
        assert [b for b in refresh_errors if b is not a and issubclass(a, b)] == []


# --- get_tokens_for_adapter -------------------------------------------------------


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"access_token_enc": None, "refresh_token_enc": "x"}],
        [{"access_token_enc": "", "refresh_token_enc": None}],
    ],
)
def test_no_stored_access_token_raises_tokens_not_stored(monkeypatch, rows):
    _mock_http(monkeypatch, lambda request: httpx.Response(200, json=rows))

    with pytest.raises(TokensNotStoredError):
        asyncio.run(get_tokens_for_adapter("acct-1"))


# --- classification --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (TokensNotStoredError("x"), "reauthorization_required", False),
        (YouTubeReauthorizationRequiredError("x"), "reauthorization_required", False),
        (YouTubePermanentRefreshError("x"), "token_refresh_rejected", False),
        (YouTubeTransientRefreshError("x"), "token_refresh_failed", True),
        (YouTubeOAuthError("malformed 200 body"), "token_refresh_failed", True),
        (SocialAccountNotFoundError("x"), "account_not_found", False),
        # Other LookupErrors are bugs, not "please reconnect".
        (KeyError("x"), "internal_error", False),
        (IndexError("x"), "internal_error", False),
        (LookupError("x"), "internal_error", False),
    ],
)
def test_error_classification(error, code, retryable):
    result = classify_error(error)

    assert (result.code, result.retryable) == (code, retryable)


# --- sync-side handling of missing tokens ----------------------------------------------


def test_missing_tokens_map_to_reauthorization_for_the_real_and_the_legacy_exception(monkeypatch):
    for raised in (TokensNotStoredError("none"), LookupError("none")):

        async def fake_get(account_id, raised=raised):
            raise raised

        monkeypatch.setattr(sync_service, "get_tokens_for_adapter", fake_get)

        with pytest.raises(SyncJobError) as exc_info:
            asyncio.run(sync_service._fetch_youtube_data("acct-1", 50))

        assert (exc_info.value.code, exc_info.value.retryable) == (
            "reauthorization_required",
            False,
        )


def test_a_malformed_token_row_is_not_reported_as_missing_credentials(monkeypatch):
    async def fake_get(account_id):
        raise KeyError("access_token_enc")

    monkeypatch.setattr(sync_service, "get_tokens_for_adapter", fake_get)

    with pytest.raises(KeyError):
        asyncio.run(sync_service._fetch_youtube_data("acct-1", 50))


# --- refresh_and_store_tokens ------------------------------------------------------------


def _patch_stored(monkeypatch, *, result=None, error=None):
    async def fake_get(account_id):
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(youtube_tokens, "get_tokens_for_adapter", fake_get)


@pytest.mark.parametrize("error", [TokensNotStoredError("none"), LookupError("none")])
def test_refresh_with_no_stored_tokens_requires_reauthorization(monkeypatch, error):
    _patch_stored(monkeypatch, error=error)

    with pytest.raises(YouTubeReauthorizationRequiredError):
        asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))


@pytest.mark.parametrize(
    "stored", [{"access": "a", "refresh": None}, {"access": "a", "refresh": ""}]
)
def test_refresh_without_a_refresh_token_requires_reauthorization(monkeypatch, stored):
    _patch_stored(monkeypatch, result=stored)

    with pytest.raises(YouTubeReauthorizationRequiredError):
        asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))


def test_undecryptable_stored_tokens_are_permanent_not_retried(monkeypatch):
    _patch_stored(monkeypatch, error=InvalidToken())

    with pytest.raises(YouTubePermanentRefreshError):
        asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))


def test_a_malformed_row_during_refresh_is_not_reauthorization(monkeypatch):
    _patch_stored(monkeypatch, error=KeyError("refresh_token_enc"))

    with pytest.raises(KeyError):
        asyncio.run(youtube_tokens.refresh_and_store_tokens("acct-1"))


# --- refresh_access_token: permanent vs transient --------------------------------------


def _refresh_with(monkeypatch, status, body=None):
    _mock_http(
        monkeypatch, lambda request: httpx.Response(status, json=body if body is not None else {})
    )
    return asyncio.run(refresh_access_token("stored-refresh-token"))


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            400,
            {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
            YouTubeReauthorizationRequiredError,
        ),
        (400, {"error": "invalid_request"}, YouTubePermanentRefreshError),
        (400, {"error": "invalid_scope"}, YouTubePermanentRefreshError),
        (400, {"error": "unsupported_grant_type"}, YouTubePermanentRefreshError),
        (401, {"error": "invalid_client"}, YouTubePermanentRefreshError),
        (403, {}, YouTubePermanentRefreshError),
        (404, {}, YouTubePermanentRefreshError),
        (408, {}, YouTubeTransientRefreshError),
        (425, {}, YouTubeTransientRefreshError),
        (429, {"error": "rate_limit_exceeded"}, YouTubeTransientRefreshError),
        (500, {}, YouTubeTransientRefreshError),
        (502, {}, YouTubeTransientRefreshError),
        (503, {"error": "backendError"}, YouTubeTransientRefreshError),
        (400, {"error": "temporarily_unavailable"}, YouTubeTransientRefreshError),
        (400, {"error": "server_error"}, YouTubeTransientRefreshError),
    ],
)
def test_refresh_failure_is_classified_by_status_and_oauth_error(
    monkeypatch, status, body, expected
):
    with pytest.raises(expected) as exc_info:
        _refresh_with(monkeypatch, status, body)

    assert type(exc_info.value) is expected
    # Neither the response body nor the token ever ends up in the exception text.
    assert "revoked" not in str(exc_info.value) and "stored-refresh-token" not in str(
        exc_info.value
    )


def test_unparseable_error_body_with_a_client_error_is_permanent(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(400, content=b"<html>nope</html>"))

    with pytest.raises(YouTubePermanentRefreshError):
        asyncio.run(refresh_access_token("stored-refresh-token"))


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError("x"), httpx.ReadTimeout("x"), httpx.ConnectTimeout("x")]
)
def test_network_failures_during_refresh_are_transient(monkeypatch, failure):
    def handler(request):
        raise failure

    _mock_http(monkeypatch, handler)

    with pytest.raises(YouTubeTransientRefreshError):
        asyncio.run(refresh_access_token("stored-refresh-token"))


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_refresh_token_requires_reauthorization(blank):
    with pytest.raises(YouTubeReauthorizationRequiredError):
        asyncio.run(refresh_access_token(blank))


def test_refresh_errors_flow_through_to_the_right_job_outcome():
    cases = [
        (YouTubeReauthorizationRequiredError("x"), False),
        (YouTubePermanentRefreshError("x"), False),
        (YouTubeTransientRefreshError("x"), True),
    ]
    for error, retryable in cases:
        assert classify_error(error).retryable is retryable


# --- settings ------------------------------------------------------------------------------


def test_default_lease_settings_are_valid_and_existing_settings_remain():
    fresh = Settings()

    assert fresh.youtube_sync_heartbeat_interval_seconds * 2 <= fresh.youtube_sync_lease_seconds
    for name in (
        "youtube_sync_dispatch_interval_seconds",
        "youtube_sync_min_interval_seconds",
        "youtube_sync_active_job_timeout_seconds",
        "youtube_sync_post_limit",
        "youtube_sync_max_retries",
        "youtube_sync_retry_backoff_seconds",
        "youtube_sync_retry_backoff_max_seconds",
    ):
        assert hasattr(fresh, name)


def test_heartbeat_interval_must_leave_room_for_missed_beats():
    with pytest.raises(ValidationError):
        Settings(youtube_sync_lease_seconds=60, youtube_sync_heartbeat_interval_seconds=40)
