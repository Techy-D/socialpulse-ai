from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from postgrest.exceptions import APIError
from pydantic import BaseModel

from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client

router = APIRouter(prefix="/workspaces/{workspace_id}/sync-jobs", tags=["sync-jobs"])

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_OFFSET = 10_000

# Safe fields only: no snapshot time, no lease/worker details, no internal details.
_COLUMNS = (
    "id,workspace_id,social_account_id,platform,status,attempts,scheduled_at,"
    "started_at,finished_at,error_code,posts_synced,metrics_synced"
)


class SyncJobResponse(BaseModel):
    id: UUID
    workspace_id: UUID
    social_account_id: UUID
    platform: str
    status: Literal["queued", "running", "retrying", "succeeded", "failed"]
    attempts: int
    scheduled_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # Short machine-readable code, e.g. "rate_limited"; never an exception message.
    error_code: str | None = None
    posts_synced: int
    metrics_synced: int


class SyncJobListResponse(BaseModel):
    # Newest first. Request the next page with offset + limit while has_more is true.
    items: list[SyncJobResponse]
    limit: int
    offset: int
    has_more: bool


@router.get("", response_model=SyncJobListResponse)
def list_sync_jobs(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
):
    """List the workspace's most recent sync jobs, newest first, so the frontend can find job ids.

    Only this workspace's jobs are ever queried. One extra row is fetched to tell
    whether another page exists.
    """
    try:
        rows = (
            get_supabase_client()
            .table("sync_jobs")
            .select(_COLUMNS)
            .eq("workspace_id", str(workspace_id))
            # id breaks ties so pages never repeat or skip rows.
            .order("created_at", desc=True)
            .order("id", desc=True)
            .range(offset, offset + limit)
            .execute()
            .data
        ) or []
    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not load sync jobs.",
        ) from exc

    return SyncJobListResponse(
        items=[SyncJobResponse(**row) for row in rows[:limit]],
        limit=limit,
        offset=offset,
        has_more=len(rows) > limit,
    )


@router.get("/{job_id}", response_model=SyncJobResponse)
def get_sync_job(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    job_id: UUID,
):
    """Return a sync job's status. Jobs of other workspaces look like missing jobs."""
    try:
        rows = (
            get_supabase_client()
            .table("sync_jobs")
            .select(_COLUMNS)
            .eq("id", str(job_id))
            .eq("workspace_id", str(workspace_id))
            .limit(1)
            .execute()
            .data
        )
    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not load the sync job.",
        ) from exc

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sync job not found.",
        )
    return SyncJobResponse(**rows[0])
