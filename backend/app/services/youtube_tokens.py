"""Refreshes a stored YouTube access token and persists the result."""

from __future__ import annotations

from cryptography.fernet import InvalidToken

from app.services.token_store import get_tokens_for_adapter, save_tokens
from app.services.youtube_oauth import (
    YouTubePermanentRefreshError,
    YouTubeReauthorizationRequiredError,
    refresh_access_token,
)


async def refresh_and_store_tokens(account_id: str) -> str:
    """Refresh the account's access token, store it, and return the new token.

    save_tokens() keeps the existing refresh token when Google does not rotate
    it. Supabase failures (httpx.HTTPError) and TokenEncryptionConfigError
    propagate to the caller.

    Raises YouTubeReauthorizationRequiredError if no usable refresh token is
    stored or Google has revoked it.
    """
    try:
        stored = await get_tokens_for_adapter(account_id)
    except (KeyError, IndexError):
        # A malformed row is a bug, not "no tokens": never ask the user to reconnect for it.
        raise
    except LookupError:
        raise YouTubeReauthorizationRequiredError("no stored tokens for this account") from None
    except InvalidToken:
        # Retrying cannot fix an undecryptable token.
        raise YouTubePermanentRefreshError("stored tokens could not be decrypted") from None

    refresh = stored.get("refresh")
    if not refresh:
        raise YouTubeReauthorizationRequiredError("no stored refresh token for this account")

    tokens = await refresh_access_token(refresh)
    await save_tokens(
        account_id,
        tokens.access_token,
        tokens.refresh_token,
        tokens.expires_at,
    )
    return tokens.access_token
