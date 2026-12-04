from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from postgrest.exceptions import APIError

from app.core.auth import get_current_user
from app.db.supabase_client import get_supabase_client

router = APIRouter(prefix="/supabase", tags=["supabase"])


@router.get("/connection", status_code=status.HTTP_200_OK)
def check_supabase_connection(
    _current_user: Annotated[dict, Depends(get_current_user)],
):
    """Check backend connectivity to Supabase without exposing credentials."""
    try:
        client = get_supabase_client()
        client.table("workspaces").select("id").limit(1).execute()
    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase connection failed. Check the backend configuration and Supabase availability.",
        ) from exc

    return {
        "status": "connected",
        "service": "supabase",
        "database": "reachable",
    }
