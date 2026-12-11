"""Google OAuth helpers for YouTube: authorization URL, code exchange, refresh, channel lookup."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"

YOUTUBE_PLATFORM = "youtube"

# Least privilege: read-only access to the connected channel's data.
YOUTUBE_SCOPES = ("https://www.googleapis.com/auth/youtube.readonly",)


class OAuthConfigError(Exception):
    """Google OAuth settings are missing."""


class YouTubeOAuthError(Exception):
    """Google rejected the request, was unreachable, or returned a malformed response."""


class MultipleYouTubeChannelsError(YouTubeOAuthError):
    """The Google account returned more than one channel; not supported yet."""


class YouTubeReauthorizationRequiredError(YouTubeOAuthError):
    """The stored refresh token is missing or no longer valid; the user must reconnect."""


class YouTubeTransientRefreshError(YouTubeOAuthError):
    """A token refresh failed for a reason that may clear up by itself (retry is fine).

    Network failures, timeouts, HTTP 408/425/429, HTTP 5xx.
    """


class YouTubePermanentRefreshError(YouTubeOAuthError):
    """A token refresh failed and retrying cannot help.

    Google rejected the request itself (e.g. invalid_client, invalid_request,
    other 4xx) or the stored token cannot be decrypted. Reconnecting the account
    is the remedy only for YouTubeReauthorizationRequiredError (invalid_grant).
    """


@dataclass(frozen=True)
class GoogleTokens:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    expires_at: str


@dataclass(frozen=True)
class YouTubeChannel:
    channel_id: str
    title: str


def ensure_youtube_oauth_configured() -> None:
    """Raise OAuthConfigError if required Google OAuth settings are unset."""
    if not settings.google_oauth_client_id or not settings.google_oauth_redirect_uri:
        raise OAuthConfigError("Google OAuth configuration is missing")


def ensure_youtube_token_exchange_configured() -> None:
    """Like ensure_youtube_oauth_configured, plus the client secret."""
    ensure_youtube_oauth_configured()
    if not settings.google_oauth_client_secret:
        raise OAuthConfigError("Google OAuth configuration is missing")


def build_youtube_authorization_url(
    *,
    state: str,
    code_challenge: str,
    code_challenge_method: str = "S256",
) -> str:
    ensure_youtube_oauth_configured()

    params = {
        "client_id": settings.google_oauth_client_id,
        "redirect_uri": settings.google_oauth_redirect_uri,
        "response_type": "code",
        "scope": " ".join(YOUTUBE_SCOPES),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        # Needed so Google issues a refresh token.
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def _json_object(response: httpx.Response, what: str) -> dict:
    """Parse a JSON object body, or raise a controlled error (never echoing the body)."""
    try:
        body = response.json()
    except ValueError:
        raise YouTubeOAuthError(f"unreadable {what} response") from None
    if not isinstance(body, dict):
        raise YouTubeOAuthError(f"unexpected {what} response shape")
    return body


def _oauth_error_code(response: httpx.Response) -> str | None:
    """Return Google's short OAuth error code (e.g. invalid_grant), if present.

    Only the code is read; it is never logged or returned to API callers.
    """
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    code = body.get("error")
    return code if isinstance(code, str) else None


# Statuses and OAuth error codes that mean "try again later", never "give up".
_TRANSIENT_REFRESH_STATUSES = frozenset({408, 425, 429})
_TRANSIENT_REFRESH_ERROR_CODES = frozenset({"temporarily_unavailable", "server_error"})


def _is_transient_refresh_failure(status_code: int, error_code: str | None) -> bool:
    return (
        status_code >= 500
        or status_code in _TRANSIENT_REFRESH_STATUSES
        or error_code in _TRANSIENT_REFRESH_ERROR_CODES
    )


def _validated_expires_at(expires_in: object) -> str:
    """Return an ISO expiry timestamp, or raise YouTubeOAuthError.

    expires_in must be a finite number greater than zero (not a bool). Values
    that overflow float conversion or datetime arithmetic are rejected too.
    """
    if (
        expires_in is None
        or isinstance(expires_in, bool)
        or not isinstance(expires_in, (int, float))
    ):
        raise YouTubeOAuthError("token response had an invalid expiry")

    try:
        # math.isfinite raises OverflowError for ints too large for a float, and
        # timedelta/datetime arithmetic raises it for absurdly large durations.
        if math.isfinite(expires_in) and expires_in > 0:
            return (datetime.now(UTC) + timedelta(seconds=expires_in)).isoformat()
    except (OverflowError, ValueError):
        pass

    raise YouTubeOAuthError("token response had an invalid expiry")


def _validate_token_type(token_type: object) -> None:
    if not isinstance(token_type, str) or token_type.strip().lower() != "bearer":
        raise YouTubeOAuthError("token response had an unexpected token type")


def _validate_granted_scope(scope: object) -> None:
    """Require the response to confirm every requested scope."""
    if not isinstance(scope, str) or not scope.strip():
        raise YouTubeOAuthError("token response had a missing or invalid scope")
    if not set(YOUTUBE_SCOPES).issubset(scope.split()):
        raise YouTubeOAuthError("required YouTube scope was not granted")


def _parse_token_body(body: dict, *, require_scope: bool) -> GoogleTokens:
    """Validate a Google token response.

    The authorization-code exchange must confirm the scope. A refresh response
    usually omits it, so it is checked only when present.
    """
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise YouTubeOAuthError("token response had no access token")

    refresh = body.get("refresh_token")
    if refresh is not None and not isinstance(refresh, str):
        raise YouTubeOAuthError("token response had an invalid refresh token")

    _validate_token_type(body.get("token_type"))

    scope = body.get("scope")
    if require_scope or scope is not None:
        _validate_granted_scope(scope)

    expires_at = _validated_expires_at(body.get("expires_in"))

    return GoogleTokens(
        access_token=access,
        refresh_token=refresh or None,
        expires_at=expires_at,
    )


async def exchange_code_for_tokens(*, code: str, code_verifier: str) -> GoogleTokens:
    """Exchange the authorization code (with the PKCE verifier) for tokens."""
    ensure_youtube_token_exchange_configured()

    data = {
        "client_id": settings.google_oauth_client_id,
        "client_secret": settings.google_oauth_client_secret,
        "code": code,
        "code_verifier": code_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": settings.google_oauth_redirect_uri,
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(GOOGLE_TOKEN_URL, data=data)
    except httpx.RequestError as exc:
        # Exception type only: messages can include request details.
        logger.error("Google token request failed: %s", type(exc).__name__)
        raise YouTubeOAuthError("token request failed") from None

    if r.status_code != 200:
        # Status only: the response and request bodies are sensitive.
        logger.error("Google token exchange failed: HTTP %s", r.status_code)
        raise YouTubeOAuthError("token exchange failed")

    return _parse_token_body(_json_object(r, "token"), require_scope=True)


async def refresh_access_token(refresh_token: str) -> GoogleTokens:
    """Obtain a new access token using a stored refresh token.

    Raises:
      * YouTubeReauthorizationRequiredError: no refresh token, or Google reports
        it invalid/revoked (invalid_grant). Permanent; the user must reconnect.
      * YouTubeTransientRefreshError: network failure, timeout, 408/425/429, 5xx.
        Safe to retry.
      * YouTubePermanentRefreshError: any other rejection (invalid_client,
        invalid_request, other 4xx). Retrying cannot help.
      * YouTubeOAuthError: a 200 response with a malformed body.

    The returned refresh_token is None unless Google rotated it; callers must
    then keep the stored one.
    """
    ensure_youtube_token_exchange_configured()

    if not isinstance(refresh_token, str) or not refresh_token.strip():
        raise YouTubeReauthorizationRequiredError("no refresh token available")

    data = {
        "client_id": settings.google_oauth_client_id,
        "client_secret": settings.google_oauth_client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(GOOGLE_TOKEN_URL, data=data)
    except httpx.RequestError as exc:
        logger.error("Google token refresh request failed: %s", type(exc).__name__)
        raise YouTubeTransientRefreshError("token refresh request failed") from None

    if r.status_code != 200:
        # Status only: the response and request bodies are sensitive.
        logger.error("Google token refresh failed: HTTP %s", r.status_code)
        error_code = _oauth_error_code(r)
        if r.status_code == 400 and error_code == "invalid_grant":
            raise YouTubeReauthorizationRequiredError("refresh token is no longer valid")
        if _is_transient_refresh_failure(r.status_code, error_code):
            raise YouTubeTransientRefreshError("token refresh failed temporarily")
        raise YouTubePermanentRefreshError("token refresh was rejected")

    return _parse_token_body(_json_object(r, "token"), require_scope=False)


async def fetch_youtube_channel(access_token: str) -> YouTubeChannel:
    """Return the single channel owned by the authenticated Google account.

    Raises MultipleYouTubeChannelsError if the account has more than one.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                YOUTUBE_CHANNELS_URL,
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.RequestError as exc:
        logger.error("YouTube channel request failed: %s", type(exc).__name__)
        raise YouTubeOAuthError("channel request failed") from None

    if r.status_code != 200:
        logger.error("YouTube channel lookup failed: HTTP %s", r.status_code)
        raise YouTubeOAuthError("channel lookup failed")

    body = _json_object(r, "channel")

    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise YouTubeOAuthError("no YouTube channel on this account")
    if len(items) > 1:
        raise MultipleYouTubeChannelsError("multiple YouTube channels returned")

    channel = items[0]
    if not isinstance(channel, dict):
        raise YouTubeOAuthError("unexpected channel item shape")

    channel_id = channel.get("id")
    if not isinstance(channel_id, str) or not channel_id.strip():
        raise YouTubeOAuthError("channel response had no valid id")

    snippet = channel.get("snippet")
    if snippet is not None and not isinstance(snippet, dict):
        raise YouTubeOAuthError("unexpected channel snippet shape")

    title = (snippet or {}).get("title")
    if not isinstance(title, str) or not title.strip():
        title = channel_id

    return YouTubeChannel(channel_id=channel_id, title=title.strip())
