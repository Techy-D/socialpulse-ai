from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.auth import get_current_user
from app.db.supabase_client import get_supabase_client

router = APIRouter(prefix="/supabase", tags=["supabase"])


@router.get("/connection", status_code=status.HTTP_200_OK)
def check_supabase_connection(
    _current_user: Annotated[dict, Depends(get_current_user)],
):
    """Check that the backend can reach Supabase PostgREST and the database.

    Authentication is required. Only a minimal ID query is performed; no
    records or credentials are returned to the caller.
    """
    try:
        client = get_supabase_client()
        # A minimal read verifies the configured URL, server key, PostgREST,
        # and access to the project's existing database schema.
        client.table("workspaces").select("id").limit(1).execute()
    except Exception:
        # Do not expose provider errors, URLs, keys, or internal details.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase connection failed. Check the backend configuration and Supabase availability.",
        )

    return {
        "status": "connected",
        "service": "supabase",
        "database": "reachable",
    }
