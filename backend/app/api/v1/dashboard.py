from datetime import date
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from postgrest.exceptions import APIError
from pydantic import BaseModel

from app.analytics.dashboard_insights import build_dashboard_insights
from app.analytics.dashboard_overview import (
    DEFAULT_GRANULARITY,
    Granularity,
    calculate_dashboard_overview,
)
from app.api.v1.analytics import (
    DEFAULT_TIMEZONE,
    _in_period,
    _load_posts,
    _resolve_timezone,
)
from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client

router = APIRouter(prefix="/workspaces/{workspace_id}/dashboard", tags=["dashboard"])
ACCOUNTS_PAGE_SIZE = 1000
FEEDBACK_PAGE_SIZE = 1000

def _load_dashboard_accounts(client, workspace_id: UUID) -> dict[str, str | None]:
    """Load all social accounts belonging to the workspace."""
    accounts: dict[str, str | None] = {}
    start = 0

    while True:
        page = (
            client.table("social_accounts")
            .select("id,platform")
            .eq("workspace_id", str(workspace_id))
            .order("id")
            .range(start, start + ACCOUNTS_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        for row in page:
            if isinstance(row, dict) and row.get("id"):
                accounts[str(row["id"])] = row.get("platform")

        if len(page) < ACCOUNTS_PAGE_SIZE:
            break

        start += ACCOUNTS_PAGE_SIZE

    return accounts

def _load_feedback_and_sentiments(
    workspace_id: UUID,
    rows: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Load feedback and sentiment results linked to this workspace's posts."""

    post_ids = list({
        str(row["id"])
        for row in rows
        if row.get("id") is not None
    })

    if not post_ids:
        return [], []

    client = get_supabase_client()

    feedback_rows = []
    start = 0

    while True:
        page = (
            client.table("feedback")
            .select("id,post_id,content,feedback_created_at")
            .eq("workspace_id", str(workspace_id))
            .in_("post_id", post_ids)
            .order("id")
            .range(start, start + FEEDBACK_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        feedback_rows.extend(
            row for row in page if isinstance(row, dict)
        )

        if len(page) < FEEDBACK_PAGE_SIZE:
            break

        start += FEEDBACK_PAGE_SIZE

    feedback_ids = list({
        str(row["id"])
        for row in feedback_rows
        if row.get("id") is not None
    })

    if not feedback_ids:
        return feedback_rows, []

    sentiment_rows = []
    start = 0

    while True:
        page = (
            client.table("sentiment_results")
            .select(
                "feedback_id,sentiment_label,sentiment_score,analyzed_at"
            )
            .in_("feedback_id", feedback_ids)
            .order("analyzed_at")
            .range(start, start + FEEDBACK_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        sentiment_rows.extend(
            row for row in page if isinstance(row, dict)
        )

        if len(page) < FEEDBACK_PAGE_SIZE:
            break

        start += FEEDBACK_PAGE_SIZE

    return feedback_rows, sentiment_rows


class DashboardOverviewResponse(BaseModel):
    workspace_id: UUID
    timezone: str
    # Resolved period: explicit bounds, else inferred from the analysed posts.
    period_start: date | None = None
    period_end: date | None = None
    granularity: Granularity
    platform: str | None = None
    overview: dict[str, Any]
    platforms: list[dict[str, Any]]
    insights: dict[str, Any]


def _normalize_platform(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip().lower() or None
    return None


def _resolve_platform(value: str | None) -> str | None:
    if value is None:
        return None

    platform = _normalize_platform(value)

    if platform is None:
        raise HTTPException(status_code=422, detail="platform must not be blank.")

    return platform


def _validate_period(period_start: date | None, period_end: date | None) -> None:
    if period_start and period_end and period_start > period_end:
        raise HTTPException(
            status_code=422,
            detail="period_start must not be after period_end.",
        )


def _load_rows(
    workspace_id: UUID,
    platform: str | None,
    period_start: date | None,
    period_end: date | None,
    tz: ZoneInfo,
) -> list[dict]:
    """Load this workspace's posts, limited to the platform filter and period.

    Ownership comes from social_accounts.workspace_id: posts are only read for
    matching account IDs and re-checked against them before analysis.
    """
    try:
        client = get_supabase_client()
        accounts = {
            account_id: account_platform
            for account_id, account_platform in _load_dashboard_accounts(
                client, workspace_id
            ).items()
            if platform is None or _normalize_platform(account_platform) == platform
        }
        posts = _load_posts(client, list(accounts)) if accounts else []

    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not load dashboard analytics.",
        ) from exc

    rows = []

    for post in posts:
        if not isinstance(post, dict):
            continue

        account_id = str(post.get("social_account_id"))

        # Defence in depth: never analyse a post outside the selected accounts.
        if account_id not in accounts or not _in_period(post, period_start, period_end, tz):
            continue

        rows.append({**post, "platform": accounts[account_id]})

    return rows


@router.get("/overview", response_model=DashboardOverviewResponse)
def get_dashboard_overview(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    period_start: Annotated[date | None, Query()] = None,
    period_end: Annotated[date | None, Query()] = None,
    tz_name: Annotated[str, Query(alias="timezone", max_length=64)] = DEFAULT_TIMEZONE,
    platform: Annotated[str | None, Query(max_length=64)] = None,
):
    """Platform-separated overview, engagement rates and trends for published posts."""
    tz = _resolve_timezone(tz_name)
    platform_filter = _resolve_platform(platform)
    _validate_period(period_start, period_end)

    rows = _load_rows(workspace_id, platform_filter, period_start, period_end, tz)

    overview = calculate_dashboard_overview(
        rows,
        period_start=period_start,
        period_end=period_end,
        tz=tz,
        granularity=DEFAULT_GRANULARITY,
    )

    data = overview.to_dict()
    try:
        feedback_rows, sentiment_rows = _load_feedback_and_sentiments(
            workspace_id,
            rows,
        )
    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not load dashboard sentiment analytics.",
        ) from exc

    insights = build_dashboard_insights(
        rows,
        tz,
        feedback_rows=feedback_rows,
        sentiment_rows=sentiment_rows,
    )

    return DashboardOverviewResponse(
        workspace_id=workspace_id,
        timezone=tz_name,
        period_start=overview.period_start,
        period_end=overview.period_end,
        granularity=DEFAULT_GRANULARITY,
        platform=platform_filter,
        overview=data["overview"],
        platforms=data["platforms"],
        insights=insights,
    )
