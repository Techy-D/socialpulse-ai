"""Workspace audit-log read endpoint."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from supabase import Client

from app.core.auth import require_workspace_roles
from app.db.supabase_client import get_supabase_client

router = APIRouter(
    prefix="/workspaces/{workspace_id}/audit-logs",
    tags=["audit-logs"],
)
require_audit_reader = require_workspace_roles("owner", "admin")


class AuditLogItem(BaseModel):
    id: UUID
    workspace_id: UUID
    actor_id: UUID | None = None
    action: str
    entity_type: str | None = None
    entity_id: UUID | None = None
    details: dict = Field(default_factory=dict)
    created_at: str


class AuditLogPage(BaseModel):
    items: list[AuditLogItem]
    limit: int
    offset: int
    has_more: bool


@router.get("", response_model=AuditLogPage)
def list_audit_logs(
    workspace_id: Annotated[UUID, Depends(require_audit_reader)],
    client: Annotated[Client, Depends(get_supabase_client)],
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Return a paginated list of audit events for a verified workspace."""
    result = (
        client.table("audit_logs")
        .select("id,workspace_id,actor_id,action,entity_type,entity_id,details,created_at")
        .eq("workspace_id", str(workspace_id))
        .order("created_at", desc=True)
        .range(offset, offset + limit)
        .execute()
    )

    rows = result.data or []
    has_more = len(rows) > limit
    visible_rows = rows[:limit]

    return AuditLogPage(
        items=visible_rows,
        limit=limit,
        offset=offset,
        has_more=has_more,
    )
