"""Single-use OAuth state with PKCE, stored hashed via Supabase REST."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

STATE_TTL = timedelta(minutes=10)
_MAX_STATE_LENGTH = 256


class InvalidOAuthStateError(Exception):
    """State is unknown, expired, already used, or malformed."""


@dataclass(frozen=True)
class CreatedOAuthState:
    state: str = field(repr=False)
    code_challenge: str = field(repr=False)
    code_challenge_method: str = "S256"


@dataclass(frozen=True)
class ConsumedOAuthState:
    user_id: str
    workspace_id: str
    code_verifier: str = field(repr=False)


def _headers(prefer: str) -> dict:
    key = settings.supabase_service_role_key
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


def _url() -> str:
    return f"{settings.supabase_url.rstrip('/')}/rest/v1/oauth_states"


def _hash_state(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def create_oauth_state(user_id: str, workspace_id: str) -> CreatedOAuthState:
    """Create and persist a state bound to a user and workspace."""
    state = secrets.token_urlsafe(32)  # 32 random bytes
    verifier = secrets.token_urlsafe(64)  # 86 chars, within RFC 7636 limits
    now = datetime.now(UTC)

    body = {
        "state_hash": _hash_state(state),
        "user_id": str(user_id),
        "workspace_id": str(workspace_id),
        "code_verifier": verifier,
        "created_at": now.isoformat(),
        "expires_at": (now + STATE_TTL).isoformat(),
    }
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            _url(),
            json=body,
            headers=_headers("return=minimal"),
        )
        if r.is_error:
            # Status only: the request body holds the verifier.
            logger.error("Failed to store OAuth state: HTTP %s", r.status_code)
        r.raise_for_status()

    return CreatedOAuthState(state=state, code_challenge=_s256_challenge(verifier))


async def consume_oauth_state(state: str) -> ConsumedOAuthState:
    """Atomically mark a state used and return its binding.

    One conditional PATCH (state_hash matches, used_at IS NULL, expires_at
    in the future) so concurrent callers cannot both succeed. The updated
    row is returned via Prefer: return=representation. Unknown, expired and
    reused states are indistinguishable to the caller by design.
    """
    if not isinstance(state, str) or not state or len(state) > _MAX_STATE_LENGTH:
        raise InvalidOAuthStateError("invalid OAuth state")

    now = datetime.now(UTC).isoformat()
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.patch(
            _url(),
            params={
                "state_hash": f"eq.{_hash_state(state)}",
                "used_at": "is.null",
                "expires_at": f"gt.{now}",
            },
            json={"used_at": now},
            headers=_headers("return=representation"),
        )
        if r.is_error:
            # Status only: the response body may contain the verifier.
            logger.error("Failed to consume OAuth state: HTTP %s", r.status_code)
        r.raise_for_status()

    rows = r.json()
    if not isinstance(rows, list) or len(rows) != 1:
        logger.warning("OAuth state rejected")
        raise InvalidOAuthStateError("invalid OAuth state")

    row = rows[0]
    return ConsumedOAuthState(
        user_id=str(row["user_id"]),
        workspace_id=str(row["workspace_id"]),
        code_verifier=row["code_verifier"],
    )
