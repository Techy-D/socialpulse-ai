"""Workspace negative-sentiment alert endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from supabase import Client

from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.services.negative_sentiment_alerts import (
    evaluate_negative_sentiment_alert,
)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/alerts",
    tags=["alerts"],
)


class NegativeSentimentAlertRequest(BaseModel):
    threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    min_sample_size: int = Field(default=3, ge=1)


@router.post("/negative-sentiment/evaluate")
def evaluate_negative_sentiment(
    payload: NegativeSentimentAlertRequest,
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    client: Annotated[Client, Depends(get_supabase_client)],
):
    """Evaluate negative sentiment and notify workspace members if needed."""
    return evaluate_negative_sentiment_alert(
        client,
        workspace_id,
        threshold=payload.threshold,
        min_sample_size=payload.min_sample_size,
    )
