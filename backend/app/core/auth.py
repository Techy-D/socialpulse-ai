import logging
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings

logger = logging.getLogger(__name__)

security = HTTPBearer(auto_error=False)


class WorkspaceMembershipCheckError(Exception):
    """Membership could not be determined (Supabase unreachable or misbehaving).

    This is not an authorization result: callers must not treat it as
    "not a member".
    """


async def get_current_user(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(security),
    ],
):
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication token is missing",
        )

    token = credentials.credentials

    if not settings.supabase_url or not settings.supabase_anon_key:
        raise HTTPException(
            status_code=500,
            detail="Supabase configuration is missing",
        )

    headers = {
        "apikey": settings.supabase_anon_key,
        "Authorization": f"Bearer {token}",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{settings.supabase_url.rstrip('/')}/auth/v1/user",
                headers=headers,
            )

        if response.status_code != 200:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired token",
            )

        return response.json()

    except httpx.RequestError:
        raise HTTPException(
            status_code=503,
            detail="Could not contact Supabase authentication service",
        )


async def verify_workspace_membership(user_id: str, workspace_id: str) -> bool:
    """Return True if the user belongs to the workspace, False if they do not.

    Uses the service role (bypasses RLS) and checks both workspace_id and
    user_id. Raises WorkspaceMembershipCheckError when the answer cannot be
    determined, so an outage is never mistaken for a missing membership.
    """
    if not settings.supabase_url or not settings.supabase_service_role_key:
        logger.error("Workspace membership check skipped: Supabase configuration is missing")
        raise WorkspaceMembershipCheckError("Supabase configuration is missing")

    headers = {
        "apikey": settings.supabase_service_role_key,
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{settings.supabase_url.rstrip('/')}/rest/v1/workspace_members",
                params={
                    "workspace_id": f"eq.{workspace_id}",
                    "user_id": f"eq.{user_id}",
                    "select": "role",
                    "limit": "1",
                },
                headers=headers,
            )
    except httpx.RequestError as exc:
        # Exception type only: messages can include request details.
        logger.error("Workspace membership request failed: %s", type(exc).__name__)
        raise WorkspaceMembershipCheckError("membership request failed") from None

    if response.status_code != 200:
        # Status only: response bodies are never logged.
        logger.error("Workspace membership check failed: HTTP %s", response.status_code)
        raise WorkspaceMembershipCheckError("membership check failed")

    try:
        rows = response.json()
    except ValueError:
        raise WorkspaceMembershipCheckError("unreadable membership response") from None
    if not isinstance(rows, list):
        raise WorkspaceMembershipCheckError("unexpected membership response shape")

    return len(rows) > 0


async def require_workspace(
    workspace_id: UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> UUID:
    """Checks that the logged-in user belongs to this workspace.
    FastAPI uses the service role (bypasses RLS), so EVERY route that touches
    workspace data must depend on this.

    Usage in a route:
        workspace_id: UUID = Depends(require_workspace)
    """
    try:
        is_member = await verify_workspace_membership(
            str(current_user["id"]),
            str(workspace_id),
        )
    except WorkspaceMembershipCheckError:
        raise HTTPException(
            status_code=503,
            detail="Could not verify workspace access",
        ) from None

    if not is_member:
        raise HTTPException(
            status_code=403,
            detail="Not a member of this workspace",
        )

    return workspace_id


async def get_workspace_member_role(user_id: str, workspace_id: str) -> str | None:
    """Return the user's role in a workspace, or None if they are not a member."""
    if not settings.supabase_url or not settings.supabase_service_role_key:
        logger.error("Workspace role check skipped: Supabase configuration is missing")
        raise WorkspaceMembershipCheckError("Supabase configuration is missing")

    headers = {
        "apikey": settings.supabase_service_role_key,
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{settings.supabase_url.rstrip('/')}/rest/v1/workspace_members",
                params={
                    "workspace_id": f"eq.{workspace_id}",
                    "user_id": f"eq.{user_id}",
                    "select": "role",
                    "limit": "1",
                },
                headers=headers,
            )
    except httpx.RequestError as exc:
        logger.error("Workspace role request failed: %s", type(exc).__name__)
        raise WorkspaceMembershipCheckError("role request failed") from None

    if response.status_code != 200:
        logger.error("Workspace role check failed: HTTP %s", response.status_code)
        raise WorkspaceMembershipCheckError("role check failed")

    try:
        rows = response.json()
    except ValueError:
        raise WorkspaceMembershipCheckError("unreadable role response") from None

    if not isinstance(rows, list):
        raise WorkspaceMembershipCheckError("unexpected role response shape")

    if not rows:
        return None

    role = rows[0].get("role")
    if not isinstance(role, str):
        raise WorkspaceMembershipCheckError("invalid workspace role")

    return role


def require_workspace_roles(*allowed_roles: str):
    """Create a dependency that verifies workspace membership and role."""
    allowed = frozenset(allowed_roles)
    valid_roles = {"owner", "admin", "member"}

    if not allowed or not allowed.issubset(valid_roles):
        raise ValueError("Allowed roles must be owner, admin, or member")

    async def _require_role(
        workspace_id: UUID,
        current_user: Annotated[dict, Depends(get_current_user)],
    ) -> str:
        try:
            role = await get_workspace_member_role(
                str(current_user["id"]),
                str(workspace_id),
            )
        except WorkspaceMembershipCheckError:
            raise HTTPException(
                status_code=503,
                detail="Could not verify workspace access",
            ) from None

        if role is None:
            raise HTTPException(
                status_code=403,
                detail="Not a member of this workspace",
            )

        if role not in allowed:
            raise HTTPException(
                status_code=403,
                detail="Insufficient workspace permissions",
            )

        return workspace_id

    return _require_role
