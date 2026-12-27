import logging
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from app.core.auth import (
    WorkspaceMembershipCheckError,
    get_current_user,
    get_workspace_member_role,
    require_workspace_roles,
    verify_workspace_membership,
)
from app.core.config import settings
from app.core.crypto import TokenEncryptionConfigError, encrypt_token
from app.services.oauth_state import (
    InvalidOAuthStateError,
    consume_oauth_state,
    create_oauth_state,
)
from app.services.social_accounts import (
    DuplicateSocialAccountError,
    SocialAccountError,
    create_social_account,
    find_social_account_id,
)
from app.services.token_store import TokenStoreError, save_tokens
from app.services.youtube_oauth import (
    YOUTUBE_PLATFORM,
    MultipleYouTubeChannelsError,
    OAuthConfigError,
    YouTubeOAuthError,
    build_youtube_authorization_url,
    ensure_youtube_oauth_configured,
    ensure_youtube_token_exchange_configured,
    exchange_code_for_tokens,
    fetch_youtube_channel,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/youtube/oauth",
    tags=["youtube"],
)
require_account_admin = require_workspace_roles("owner", "admin")

# Google redirects the browser to one fixed URI, so the callback cannot carry
# the workspace in its path. The workspace comes from the consumed OAuth state.
callback_router = APIRouter(
    prefix="/youtube/oauth",
    tags=["youtube"],
)


class AuthorizationUrlResponse(BaseModel):
    authorization_url: str


class CallbackResponse(BaseModel):
    status: str


@router.post("/authorize", response_model=AuthorizationUrlResponse)
async def start_youtube_oauth(
    response: Response,
    workspace_id: Annotated[UUID, Depends(require_account_admin)],
    current_user: Annotated[dict, Depends(get_current_user)],
):
    try:
        # Validate configuration before any state is persisted.
        ensure_youtube_oauth_configured()

        created = await create_oauth_state(
            user_id=current_user["id"],
            workspace_id=str(workspace_id),
        )
        url = build_youtube_authorization_url(
            state=created.state,
            code_challenge=created.code_challenge,
            code_challenge_method=created.code_challenge_method,
        )
    except OAuthConfigError:
        raise HTTPException(
            status_code=500,
            detail="Google OAuth configuration is missing",
        )
    except httpx.HTTPError:
        # create_oauth_state already logged the status; never log bodies.
        raise HTTPException(
            status_code=503,
            detail="Could not start YouTube authorization",
        )

    # The URL carries a single-use state; keep it out of caches.
    response.headers["Cache-Control"] = "no-store"
    return AuthorizationUrlResponse(authorization_url=url)


def _fail(status_code: int, detail: str) -> HTTPException:
    """A generic error response that must not be cached and exposes no internals."""
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers={"Cache-Control": "no-store"},
    )


def _ensure_callback_ready() -> None:
    """Fail fast, before the single-use state is consumed or the code is spent."""
    try:
        ensure_youtube_token_exchange_configured()
    except OAuthConfigError:
        raise _fail(500, "Google OAuth configuration is missing") from None

    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise _fail(500, "Server configuration is missing")

    try:
        # Probe only: validates TOKEN_ENCRYPTION_KEY without storing anything.
        encrypt_token("configuration-check")
    except TokenEncryptionConfigError:
        raise _fail(500, "Token encryption is not configured correctly") from None


@callback_router.get("/callback", response_model=CallbackResponse)
async def youtube_oauth_callback(
    response: Response,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    _ensure_callback_ready()

    # Single-use: consumed even when Google reports an error, so it cannot be replayed.
    try:
        consumed = await consume_oauth_state(state or "")
    except InvalidOAuthStateError:
        raise _fail(400, "Invalid or expired OAuth state") from None
    except httpx.HTTPError:
        raise _fail(503, "Could not complete YouTube authorization") from None

    if error or not code:
        # Never echo Google's error values; they come from the query string.
        logger.warning("YouTube authorization was not granted")
        raise _fail(400, "YouTube authorization was not granted")

    # Revalidate membership: it may have been revoked since the flow began.
    # This runs before the authorization code is exchanged or anything is stored.
    try:
        is_member = await verify_workspace_membership(
            consumed.user_id,
            consumed.workspace_id,
        )
    except WorkspaceMembershipCheckError:
        # Could not determine membership: an outage, not an authorization result.
        raise _fail(503, "Could not verify workspace access") from None

    if not is_member:
        logger.warning("YouTube OAuth callback rejected: user is no longer a workspace member")
        raise _fail(403, "Not a member of this workspace")

    # The role may also have been lowered since the flow began.
    try:
        role = await get_workspace_member_role(consumed.user_id, consumed.workspace_id)
    except WorkspaceMembershipCheckError:
        raise _fail(503, "Could not verify workspace access") from None

    if role not in ("owner", "admin"):
        logger.warning("YouTube OAuth callback rejected: insufficient workspace role")
        raise _fail(403, "Insufficient workspace permissions")

    try:
        tokens = await exchange_code_for_tokens(
            code=code,
            code_verifier=consumed.code_verifier,
        )
        channel = await fetch_youtube_channel(tokens.access_token)

        account_id = await find_social_account_id(
            consumed.workspace_id,
            YOUTUBE_PLATFORM,
            channel.channel_id,
        )
        if account_id is None:
            if not tokens.refresh_token:
                logger.warning("Google returned no refresh token for a new account")
                raise _fail(400, "Google did not return a refresh token; please try again")
            account_id = await create_social_account(
                consumed.workspace_id,
                YOUTUBE_PLATFORM,
                channel.title,
                channel.channel_id,
            )

        await save_tokens(
            account_id,
            tokens.access_token,
            tokens.refresh_token,
            tokens.expires_at,
        )
    except HTTPException:
        raise
    except MultipleYouTubeChannelsError:
        raise _fail(
            409,
            "This Google account has multiple YouTube channels, which is not supported yet",
        ) from None
    except YouTubeOAuthError:
        raise _fail(502, "YouTube authorization failed") from None
    except DuplicateSocialAccountError:
        raise _fail(409, "Conflicting accounts exist for this YouTube channel") from None
    except SocialAccountError:
        raise _fail(503, "Could not save the YouTube account") from None
    except TokenEncryptionConfigError:
        raise _fail(500, "Token encryption is not configured correctly") from None
    except TokenStoreError:
        raise _fail(500, "Could not store YouTube credentials") from None
    except httpx.HTTPError:
        raise _fail(503, "Could not store YouTube credentials") from None
    except Exception as exc:  # noqa: BLE001 - final safety net: logs only the exception type and returns a generic 500
        # Exception type only: messages and bodies may contain sensitive data.
        logger.error("YouTube OAuth callback failed unexpectedly: %s", type(exc).__name__)
        raise _fail(500, "YouTube authorization failed") from None

    response.headers["Cache-Control"] = "no-store"
    return CallbackResponse(status="connected")
