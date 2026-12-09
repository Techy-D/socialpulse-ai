import logging

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class SocialAccountError(RuntimeError):
    """A social_accounts operation failed or returned an unexpected response."""


class InvalidSocialAccountError(SocialAccountError):
    """The platform account id is empty or whitespace-only."""


class DuplicateSocialAccountError(SocialAccountError):
    """More than one account matches the same workspace, platform and channel."""


class UnresolvedConflictError(SocialAccountError):
    """The database reported a conflict but no matching account could be found."""


def _headers() -> dict:
    key = settings.supabase_service_role_key
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _url() -> str:
    return f"{settings.supabase_url.rstrip('/')}/rest/v1/social_accounts"


def _require_platform_account_id(platform_account_id: str) -> None:
    if not isinstance(platform_account_id, str) or not platform_account_id.strip():
        raise InvalidSocialAccountError("platform account id is empty")


def _rows(response: httpx.Response) -> list[dict]:
    """Parse a list of rows that each carry a string id, or raise a controlled error."""
    try:
        rows = response.json()
    except ValueError:
        raise SocialAccountError("unreadable response") from None
    if not isinstance(rows, list):
        raise SocialAccountError("unexpected response shape")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise SocialAccountError("unexpected row shape")
    return rows


async def _send(client: httpx.AsyncClient, method: str, **kwargs) -> httpx.Response:
    try:
        return await client.request(method, _url(), headers=kwargs.pop("headers"), **kwargs)
    except httpx.RequestError as exc:
        # Exception type only: messages can include request details.
        logger.error("Social account request failed: %s", type(exc).__name__)
        raise SocialAccountError("request failed") from None


async def find_social_account_id(
    workspace_id: str,
    platform: str,
    platform_account_id: str,
) -> str | None:
    """Return the id of the one matching account, or None if there is none.

    Raises InvalidSocialAccountError for an empty platform account id, and
    DuplicateSocialAccountError if several rows match.
    """
    _require_platform_account_id(platform_account_id)

    async with httpx.AsyncClient(timeout=10) as client:
        r = await _send(
            client,
            "GET",
            headers=_headers(),
            params={
                "workspace_id": f"eq.{workspace_id}",
                "platform": f"eq.{platform}",
                "platform_account_id": f"eq.{platform_account_id}",
                "select": "id",
                "limit": "2",
            },
        )
    if r.is_error:
        logger.error("Failed to look up social account: HTTP %s", r.status_code)
        raise SocialAccountError("lookup failed")

    rows = _rows(r)
    if len(rows) > 1:
        logger.error("Duplicate social accounts found for one channel")
        raise DuplicateSocialAccountError("duplicate social accounts")
    return rows[0]["id"] if rows else None


async def create_social_account(
    workspace_id: str,
    platform: str,
    account_name: str,
    platform_account_id: str,
) -> str:
    """Create a social account row and return its id.

    Relies on the database unique constraint on
    (workspace_id, platform, platform_account_id). If a concurrent request
    created the account first, Supabase answers HTTP 409 and the existing
    account's id is returned instead.

    If the lookup after a 409 finds nothing, the conflict did not come from
    the expected constraint (or the row disappeared in between). That is
    reported as UnresolvedConflictError: nothing is deleted and nothing is
    retried.
    """
    _require_platform_account_id(platform_account_id)

    async with httpx.AsyncClient(timeout=10) as client:
        r = await _send(
            client,
            "POST",
            headers={**_headers(), "Prefer": "return=representation"},
            json={
                "workspace_id": workspace_id,
                "platform": platform,
                "account_name": account_name,
                "platform_account_id": platform_account_id,
            },
        )

    if r.status_code == 409:
        existing = await find_social_account_id(workspace_id, platform, platform_account_id)
        if existing is None:
            # Status only: no identifiers or response bodies in logs.
            logger.error("Social account insert returned HTTP 409 but no matching account exists")
            raise UnresolvedConflictError("conflict without a matching account")
        return existing

    if r.is_error:
        logger.error("Failed to create social account: HTTP %s", r.status_code)
        raise SocialAccountError("create failed")

    created = _rows(r)
    if len(created) != 1:
        raise SocialAccountError("create returned an unexpected number of rows")
    return created[0]["id"]
