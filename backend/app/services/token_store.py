import logging

import httpx

from app.core.config import settings
from app.core.crypto import decrypt_token, encrypt_token

logger = logging.getLogger(__name__)


class TokenStoreError(RuntimeError):
    """Tokens could not be stored."""


class SocialAccountNotFoundError(TokenStoreError):
    """No social_accounts row matched the given account id."""


class TokensNotStoredError(LookupError):
    """No usable access token is stored for the social account."""


def _headers() -> dict:
    key = settings.supabase_service_role_key
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _url() -> str:
    return f"{settings.supabase_url.rstrip('/')}/rest/v1/social_accounts"


async def save_tokens(
    account_id: str,
    access: str,
    refresh: str | None,
    expires_at: str | None,
) -> None:
    """Encrypt the tokens, then store only the ciphertext.

    Raises SocialAccountNotFoundError if no row was updated.
    """
    body = {
        "access_token_enc": encrypt_token(access),
        "token_expires_at": expires_at,
    }
    # Only overwrite the refresh token when Google issued a new one; omitting
    # the column leaves any previously stored refresh token untouched.
    if refresh:
        body["refresh_token_enc"] = encrypt_token(refresh)

    headers = {**_headers(), "Prefer": "return=representation"}
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.patch(
            _url(),
            params={"id": f"eq.{account_id}", "select": "id"},
            json=body,
            headers=headers,
        )
        if r.is_error:
            # Status only: request and response bodies are sensitive.
            logger.error("Failed to store tokens: HTTP %s", r.status_code)
        r.raise_for_status()

    rows = r.json()
    if not isinstance(rows, list) or len(rows) != 1:
        logger.error("Token update matched no social account")
        raise SocialAccountNotFoundError("no social account was updated")


async def get_tokens_for_adapter(account_id: str) -> dict:
    """Only adapters may call this. Never return its result from an API route.
    Never log it."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            _url(),
            headers=_headers(),
            params={
                "id": f"eq.{account_id}",
                "select": "access_token_enc,refresh_token_enc",
            },
        )
        r.raise_for_status()
    rows = r.json()
    if not rows or not rows[0].get("access_token_enc"):
        raise TokensNotStoredError("No tokens stored for this account")
    row = rows[0]
    return {
        "access": decrypt_token(row["access_token_enc"]),
        "refresh": (decrypt_token(row["refresh_token_enc"]) if row["refresh_token_enc"] else None),
    }
