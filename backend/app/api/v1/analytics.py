import logging
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from postgrest.exceptions import APIError
from pydantic import BaseModel

from app.analytics.post_diagnosis import diagnose_post
from app.analytics.posting_habits import (
    PostingHabits,
    calculate_posting_habits,
    parse_timestamp,
)
from app.analytics.posting_time_analysis import (
    PostingTimeAnalysis,
    analyze_posting_times,
)
from app.analytics.product_campaign_performance import (
    build_performance_result,
    product_matches_post,
    topic_matches_post,
)
from app.analytics.strategy_analysis import StrategyAnalysis, analyze_strategy
from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.llm.agents.strategy_agent import generate_strategy_explanation
from app.llm.schemas.strategy_explanation import StrategyExplanation

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workspaces/{workspace_id}/analytics", tags=["analytics"])

diagnosis_router = APIRouter(
    prefix="/workspaces/{workspace_id}/posts",
    tags=["post-diagnosis"],
)

DEFAULT_TIMEZONE = "Asia/Kolkata"
DEFAULT_MIN_SAMPLE_SIZE = 3

# PostgREST caps a single response (1000 rows by default), so posts are paged.
POSTS_PAGE_SIZE = 1000

_POST_COLUMNS = (
    "id,social_account_id,post_type,status,published_at,"
    "post_metrics(recorded_at,views,likes,comments,shares,reach,impressions,metric_snapshot)"
)


class HabitsAnalyticsResponse(BaseModel):
    workspace_id: UUID
    timezone: str
    # Resolved period: explicit bounds, else inferred from the analysed posts.
    period_start: date | None = None
    period_end: date | None = None
    posting_habits: dict[str, Any]
    posting_times: dict[str, Any]


class StrategyAnalyticsResponse(BaseModel):
    workspace_id: UUID
    timezone: str
    period_start: date | None = None
    period_end: date | None = None
    analysis: StrategyAnalysis
    # "unavailable" means generation or validation failed; explanation is null.
    explanation_status: Literal["ok", "unavailable"]
    explanation: StrategyExplanation | None = None


def _resolve_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise HTTPException(
            status_code=422,
            detail="Invalid timezone. Use an IANA name such as Asia/Kolkata.",
        ) from exc


def _load_accounts(client, workspace_id: UUID) -> dict[str, str | None]:
    """Map account id -> platform for this workspace only."""
    rows = (
        client.table("social_accounts")
        .select("id,platform")
        .eq("workspace_id", str(workspace_id))
        .execute()
        .data
    ) or []

    return {
        str(row["id"]): row.get("platform")
        for row in rows
        if isinstance(row, dict) and row.get("id")
    }


def _load_posts(client, account_ids: list[str]) -> list[dict]:
    """Load posts belonging to the supplied workspace account IDs."""
    posts: list[dict] = []
    start = 0

    while True:
        page = (
            client.table("posts")
            .select(_POST_COLUMNS)
            .in_("social_account_id", account_ids)
            # Stable order so pages never repeat or skip rows.
            .order("id")
            .range(start, start + POSTS_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        posts.extend(page)

        if len(page) < POSTS_PAGE_SIZE:
            return posts

        start += POSTS_PAGE_SIZE



def _load_posts(client, account_ids: list[str]) -> list[dict]:
    """Load posts belonging to the supplied workspace account IDs."""
    if not account_ids:
        return []

    posts: list[dict] = []
    start = 0

    while True:
        page = (
            client.table("posts")
            .select(_POST_COLUMNS)
            .in_("social_account_id", account_ids)
            .order("id")
            .range(start, start + POSTS_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        posts.extend(page)

        if len(page) < POSTS_PAGE_SIZE:
            return posts

        start += POSTS_PAGE_SIZE


def _load_posts_with_content(client, account_ids: list[str]) -> list[dict]:
    """Load workspace posts with content and historical metric snapshots."""
    if not account_ids:
        return []

    posts: list[dict] = []
    start = 0

    columns = (
        "id,social_account_id,content,post_type,status,published_at,"
        "post_metrics(recorded_at,views,likes,comments,shares,reach,impressions,metric_snapshot)"
    )

    while True:
        page = (
            client.table("posts")
            .select(columns)
            .in_("social_account_id", account_ids)
            .order("id")
            .range(start, start + POSTS_PAGE_SIZE - 1)
            .execute()
            .data
        ) or []

        posts.extend(row for row in page if isinstance(row, dict))

        if len(page) < POSTS_PAGE_SIZE:
            return posts

        start += POSTS_PAGE_SIZE


def _load_product(client, workspace_id: UUID, product_id: UUID):
    """Load a product only if it belongs to the requested workspace."""
    rows = (
        client.table("products")
        .select("id,workspace_id,name,description,category,keywords")
        .eq("id", str(product_id))
        .eq("workspace_id", str(workspace_id))
        .execute()
        .data
    ) or []

    return next(
        (
            row for row in rows
            if isinstance(row, dict)
            and str(row.get("workspace_id")) == str(workspace_id)
        ),
        None,
    )


def _load_workspace_content_posts(client, workspace_id: UUID) -> list[dict]:
    """Load posts belonging only to this workspace's social accounts."""
    accounts = _load_accounts(client, workspace_id)

    if not accounts:
        return []

    posts = _load_posts_with_content(client, list(accounts))

    return [
        post for post in posts
        if str(post.get("social_account_id")) in accounts
    ]


def _in_period(
    row: dict,
    start: date | None,
    end: date | None,
    tz: ZoneInfo,
) -> bool:


    """Inclusive check on the local calendar date of published_at."""
    if start is None and end is None:
        return True

    published = parse_timestamp(row.get("published_at"))

    if published is None:
        return False

    try:
        local = published.astimezone(tz).date()
    except (OverflowError, ValueError):
        return False

    return (start is None or local >= start) and (end is None or local <= end)


def _get_diagnosis_time_bucket(
    published_at: Any,
    tz: ZoneInfo,
) -> str:
    """Derive a consistent time bucket using the configured local timezone."""
    published = parse_timestamp(published_at)

    if published is None:
        return "unknown"

    try:
        hour = published.astimezone(tz).hour
    except (OverflowError, ValueError):
        return "unknown"

    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"

    return "night"


def _compute_analytics(
    workspace_id: UUID,
    period_start: date | None,
    period_end: date | None,
    tz_name: str,
    min_sample_size: int,
) -> tuple[PostingHabits, PostingTimeAnalysis]:
    """Validate, load and analyse the workspace's posts.

    Ownership comes from social_accounts.workspace_id: posts are only ever read
    for this workspace's account IDs. Both analyses receive the same rows,
    already filtered to the requested period.
    """
    tz = _resolve_timezone(tz_name)

    if period_start and period_end and period_start > period_end:
        raise HTTPException(
            status_code=422,
            detail="period_start must not be after period_end.",
        )

    try:
        client = get_supabase_client()
        platforms = _load_accounts(client, workspace_id)
        posts = _load_posts(client, list(platforms)) if platforms else []

    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not load posting analytics.",
        ) from exc

    rows = []

    for post in posts:
        if not isinstance(post, dict):
            continue

        account_id = str(post.get("social_account_id"))

        # Defence in depth: never analyse a post outside this workspace's accounts.
        if account_id not in platforms or not _in_period(post, period_start, period_end, tz):
            continue

        rows.append(
            {
                **post,
                "platform": platforms[account_id],
            }
        )

    habits = calculate_posting_habits(
        rows,
        period_start=period_start,
        period_end=period_end,
        tz=tz,
    )

    times = analyze_posting_times(
        rows,
        tz=tz,
        min_sample_size=min_sample_size,
    )

    return habits, times


@router.get("/habits", response_model=HabitsAnalyticsResponse)
def get_posting_habits(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    period_start: Annotated[date | None, Query()] = None,
    period_end: Annotated[date | None, Query()] = None,
    tz_name: Annotated[str, Query(alias="timezone", max_length=64)] = DEFAULT_TIMEZONE,
    min_sample_size: Annotated[int, Query(ge=1)] = DEFAULT_MIN_SAMPLE_SIZE,
):
    """Posting habits and best posting times for the workspace's published posts."""
    habits, times = _compute_analytics(
        workspace_id,
        period_start,
        period_end,
        tz_name,
        min_sample_size,
    )

    return HabitsAnalyticsResponse(
        workspace_id=workspace_id,
        timezone=tz_name,
        period_start=habits.period_start,
        period_end=habits.period_end,
        posting_habits=habits.to_dict(),
        posting_times=times.to_dict(),
    )


@router.get("/strategy", response_model=StrategyAnalyticsResponse)
async def get_posting_strategy(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    period_start: Annotated[date | None, Query()] = None,
    period_end: Annotated[date | None, Query()] = None,
    tz_name: Annotated[str, Query(alias="timezone", max_length=64)] = DEFAULT_TIMEZONE,
    min_sample_size: Annotated[int, Query(ge=1)] = DEFAULT_MIN_SAMPLE_SIZE,
):
    """Evidence-backed strategy analysis, with an LLM explanation if available."""
    # The database client is blocking, so keep it off the event loop.
    habits, times = await run_in_threadpool(
        _compute_analytics,
        workspace_id,
        period_start,
        period_end,
        tz_name,
        min_sample_size,
    )

    analysis = analyze_strategy(habits, times)

    explanation = None

    try:
        explanation = await generate_strategy_explanation(analysis)

    except Exception as exc:  # noqa: BLE001 - any LLM failure must not hide the analysis
        # Log only the type: messages can carry provider details or model output.
        logger.warning(
            "Strategy explanation failed (%s) for workspace %s",
            type(exc).__name__,
            workspace_id,
        )

    return StrategyAnalyticsResponse(
        workspace_id=workspace_id,
        timezone=tz_name,
        period_start=habits.period_start,
        period_end=habits.period_end,
        analysis=analysis,
        explanation_status="unavailable" if explanation is None else "ok",
        explanation=explanation,
    )


@router.get("/products/{product_id}/performance")
def get_product_performance(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    product_id: UUID,
):
    """Historical performance of published posts matching a workspace product."""
    client = get_supabase_client()
    product = _load_product(client, workspace_id, product_id)

    if product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found.",
        )

    posts = _load_workspace_content_posts(client, workspace_id)
    matched = [
        post for post in posts
        if product_matches_post(product, post.get("content"))
    ]

    return build_performance_result(
        subject_type="product",
        subject=str(product.get("name") or product_id),
        subject_id=str(product_id),
        posts=matched,
    )


@router.get("/topics/{topic}/performance")
def get_topic_performance(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    topic: str,
):
    """Historical performance of published posts matching a topic."""
    clean_topic = topic.strip()
    if not clean_topic:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Topic must not be blank.",
        )

    client = get_supabase_client()
    posts = _load_workspace_content_posts(client, workspace_id)

    matched = [
        post for post in posts
        if topic_matches_post(clean_topic, post.get("content"))
    ]

    return build_performance_result(
        subject_type="topic",
        subject=clean_topic,
        subject_id=None,
        posts=matched,
    )


@diagnosis_router.get("/{post_id}/diagnosis")
def get_post_diagnosis(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    post_id: UUID,
):
    """Return an evidence-based diagnosis for a post in the workspace."""

    tz = ZoneInfo(DEFAULT_TIMEZONE)

    try:
        client = get_supabase_client()

        # Only accounts owned by this workspace are considered.
        platforms = _load_accounts(client, workspace_id)

        if not platforms:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Post not found.",
            )

        posts = _load_posts(client, list(platforms))

    except HTTPException:
        raise

    except (RuntimeError, APIError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not load post diagnosis.",
        ) from exc

    workspace_posts = []

    for post in posts:
        if not isinstance(post, dict):
            continue

        account_id = str(post.get("social_account_id"))

        # Defence in depth: exclude posts outside the workspace.
        if account_id not in platforms:
            continue

        workspace_posts.append(
            {
                **post,
                "platform": platforms[account_id],
                "time_bucket": _get_diagnosis_time_bucket(
                    post.get("published_at"),
                    tz,
                ),
            }
        )

    target = next(
        (post for post in workspace_posts if str(post.get("id")) == str(post_id)),
        None,
    )

    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Post not found.",
        )

    return diagnose_post(
        target,
        workspace_posts,
    )
