"""Workspace-scoped post metric history and comparisons."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from postgrest.exceptions import APIError
from pydantic import BaseModel

from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.services.metric_history import PostNotFoundError, compare_snapshots, snapshot_history

router = APIRouter(prefix="/workspaces/{workspace_id}/posts", tags=["post-metrics"])
_DATABASE_ERRORS = (RuntimeError, APIError, httpx.HTTPError, OSError)


class SnapshotResponse(BaseModel):
    recorded_at: datetime
    status: Literal["success", "provider_error", "unknown"]
    values: dict[str, float | None]
    availability: dict[str, Literal["available", "unavailable", "unknown"]]


class HistoryResponse(BaseModel):
    workspace_id: UUID
    post_id: UUID
    snapshots: list[SnapshotResponse]
    next_after: datetime | None


class MetricChange(BaseModel):
    status: Literal["ok", "unavailable"]
    current: float | None
    reference: float | None
    change: float | None
    percent_change: float | None


class BaselineMetric(BaseModel):
    status: Literal["ok", "insufficient_data"]
    sample_size: int
    mean: float | None


class BaselineResponse(BaseModel):
    status: Literal["ok", "insufficient_data"]
    sample_size: int
    minimum_group_size: int
    metrics: dict[str, BaselineMetric]


class ComparisonResponse(BaseModel):
    workspace_id: UUID
    post_id: UUID
    against: Literal["baseline", "previous"]
    latest: SnapshotResponse | None
    previous: SnapshotResponse | None
    baseline: BaselineResponse | None
    metrics: dict[str, MetricChange]


def _aware(value: datetime | None, name: str) -> None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise HTTPException(status_code=422, detail=f"{name} must include a timezone.")


@router.get("/{post_id}/metrics/history", response_model=HistoryResponse)
def get_metric_history(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    post_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    after: datetime | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
):
    """Return chronological snapshots, using the last timestamp as the next cursor."""
    for value, name in ((after, "after"), (start, "start"), (end, "end")):
        _aware(value, name)
    if start and end and start > end:
        raise HTTPException(status_code=422, detail="start must not be after end.")
    if after and end and after > end:
        raise HTTPException(status_code=422, detail="after must not be after end.")
    try:
        return snapshot_history(
            get_supabase_client(),
            str(workspace_id),
            str(post_id),
            limit=limit,
            after=after,
            start=start,
            end=end,
        )
    except PostNotFoundError:
        raise HTTPException(status_code=404, detail="Post not found.") from None
    except _DATABASE_ERRORS:
        raise HTTPException(status_code=503, detail="Could not load metric history.") from None


@router.get("/{post_id}/metrics/comparison", response_model=ComparisonResponse)
def get_metric_comparison(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    post_id: UUID,
    against: Literal["baseline", "previous"] = "baseline",
    previous_at: datetime | None = None,
):
    """Compare the latest snapshot with a peer baseline or an earlier snapshot."""
    _aware(previous_at, "previous_at")
    if previous_at and against != "previous":
        raise HTTPException(status_code=422, detail="previous_at requires against=previous.")
    try:
        return compare_snapshots(
            get_supabase_client(),
            str(workspace_id),
            str(post_id),
            against=against,
            previous_at=previous_at,
        )
    except PostNotFoundError:
        raise HTTPException(status_code=404, detail="Post not found.") from None
    except ValueError:
        raise HTTPException(
            status_code=422, detail="Invalid previous snapshot timestamp."
        ) from None
    except _DATABASE_ERRORS:
        raise HTTPException(status_code=503, detail="Could not compare metrics.") from None
