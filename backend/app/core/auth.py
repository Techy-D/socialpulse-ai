from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings

security = HTTPBearer(auto_error=False)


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
                    "user_id": f"eq.{current_user['id']}",
                    "select": "role",
                },
                headers=headers,
            )
    except httpx.RequestError:
        raise HTTPException(
            status_code=503,
            detail="Could not verify workspace access",
        )

    if response.status_code != 200 or not response.json():
        raise HTTPException(
            status_code=403,
            detail="Not a member of this workspace",
        )

    return workspace_id
