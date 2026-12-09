import httpx

from app.core.config import settings
from app.core.crypto import decrypt_token, encrypt_token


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
    """Encrypt the tokens, then store only the ciphertext."""
    body = {
        "access_token_enc": encrypt_token(access),
        "token_expires_at": expires_at,
    }
    if refresh:
        body["refresh_token_enc"] = encrypt_token(refresh)
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.patch(
            _url(),
            params={"id": f"eq.{account_id}"},
            json=body,
            headers=_headers(),
        )
        if r.is_error:
            print("Supabase status:", r.status_code)
            print("Supabase response:", r.text)

    r.raise_for_status()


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
    if not rows or not rows[0]["access_token_enc"]:
        raise LookupError("No tokens stored for this account")
    row = rows[0]
    return {
        "access": decrypt_token(row["access_token_enc"]),
        "refresh": (decrypt_token(row["refresh_token_enc"]) if row["refresh_token_enc"] else None),
    }
