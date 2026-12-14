"""Dashboard overview calculations (Day 8).

Pure calculation layer: standard library plus the existing analytics modules.
Accepts already-fetched post rows (mappings) and returns frozen dataclasses
with a JSON-serializable ``to_dict()``.

Expected post row keys (extra keys are ignored):
    id, status, published_at, platform, post_metrics
``platform`` may also be nested as ``social_accounts: {"platform": ...}``;
``metrics`` is accepted as a fallback for ``post_metrics``.

Eligibility and deduplication follow ``posting_habits`` / ``posting_time_analysis``:
    * status "published" (case-insensitive), a valid published_at (naive = UTC)
      and a usable platform (trimmed, lower-cased). Other rows are ignored.
    * Every local date is ``aware_utc_datetime.astimezone(tz).date()``, the same
      conversion ``calculate_posting_habits`` uses. ``tz`` must be a
      ``datetime.tzinfo`` (for example ``ZoneInfo``), never a string.
    * Rows are deduplicated by post id (``_dedupe_key`` is the one private
      import, so id equivalence is identical to the existing modules).

Duplicate-id rule:
    * Rows sharing an id AND a platform are merged: earliest published_at,
      snapshot candidates combined before the latest valid one is selected.
    * If rows sharing an id disagree on platform, the post is attributed to the
      platform of the row with the earliest published_at, ties broken by the
      alphabetically smallest platform. This is independent of row order and
      matches the published_at/platform outcome of ``analyze_posting_times``.
      Snapshots of the losing platform's rows are discarded, so metrics are
      never carried across platforms (``analyze_posting_times`` would pool them).

Metrics:
    * A snapshot is valid only as a whole (``is_valid_metric_snapshot``): one
      invalid metric invalidates the snapshot. Only the latest valid snapshot
      per post is used; nothing is summed over time.
    * Totals are aggregated per platform from valid snapshots only. A zero is a
      valid reported value; a metric missing/None in the raw selected snapshot
      is not reported, even though ``parse_metric_snapshot`` maps missing
      likes/comments/shares to 0.0 for engagement. ``total`` is None when no
      valid snapshot reports the metric. Reach totals are sums of post-level
      reach, not unique audience.
    * ``posts_with_metrics`` counts posts whose selected snapshot is valid.
    * Engagement rates use ``calculate_engagement_result`` (reach, impressions,
      views precedence; positive denominator). They are averaged with
      ``safe_mean`` and never combined across platforms or denominator sources.

Trends:
    * ``day`` or ``week`` (Monday start) buckets over the resolved period,
      zero-post buckets included. Edge buckets are clipped to the period and
      posts outside the inclusive period are ignored.
    * Daily granularity is limited to periods of at most 366 days.

Raises (calculate_dashboard_overview):
    TypeError / ValueError: invalid tz or period bounds (see posting_habits),
        an unsupported granularity, or a daily period longer than 366 days.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Literal

from app.analytics.posting_habits import (
    PUBLISHED_STATUS,
    _dedupe_key,
    calculate_posting_habits,
    parse_timestamp,
)
from app.analytics.posting_time_analysis import (
    DENOMINATOR_SOURCES,
    REASON_NO_ELIGIBLE_POSTS,
    REASON_NO_FINITE_RATE,
    REASON_NO_PLATFORM_SUFFICIENT,
    REASON_NO_POSTS,
    REASON_NO_USABLE_DENOMINATOR,
    REASON_NO_VALID_SNAPSHOTS,
    STATUS_INSUFFICIENT,
    STATUS_OK,
    EngagementRate,
    MetricSnapshot,
    calculate_engagement_result,
    is_valid_metric_snapshot,
    safe_mean,
    select_denominator,
    select_latest_snapshot,
)

Granularity = Literal["day", "week"]

GRANULARITY_DAY: Granularity = "day"
GRANULARITY_WEEK: Granularity = "week"
GRANULARITIES = (GRANULARITY_DAY, GRANULARITY_WEEK)
DEFAULT_GRANULARITY: Granularity = GRANULARITY_WEEK
MAX_DAILY_PERIOD_DAYS = 366

METRICS = ("views", "reach", "impressions", "likes", "comments", "shares")


# --------------------------------------------------------------------------
# Result models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PostMetrics:
    """One unique, eligible post with its latest valid snapshot and rate."""

    platform: str
    local_date: date
    snapshot: MetricSnapshot | None
    engagement: EngagementRate | None
    exclusion_reason: str | None
    # Metrics present (not None) in the raw selected snapshot; None = unknown,
    # which aggregation treats as nothing reported.
    reported_metrics: frozenset[str] | None = None


@dataclass(frozen=True)
class MetricTotal:
    total: int | float | None
    reporting_posts: int


@dataclass(frozen=True)
class EngagementGroup:
    denominator_source: str
    analyzed_posts: int
    average_engagement_rate: float


@dataclass(frozen=True)
class EngagementSummary:
    status: str
    reason: str | None
    analyzed_posts: int
    groups: list[EngagementGroup]


@dataclass(frozen=True)
class TrendBucket:
    bucket_start: date
    bucket_end: date
    published_posts: int
    engagement: list[EngagementGroup]


@dataclass(frozen=True)
class PlatformOverview:
    platform: str
    published_posts: int
    posts_with_metrics: int
    totals: dict[str, MetricTotal]
    engagement: EngagementSummary
    trend: list[TrendBucket]


@dataclass(frozen=True)
class OverviewSummary:
    status: str
    reason: str | None
    published_posts: int
    active_posting_days: int
    total_days: int
    posts_with_metrics: int
    platform_count: int


@dataclass(frozen=True)
class DashboardOverview:
    period_start: date | None
    period_end: date | None
    granularity: str
    overview: OverviewSummary
    platforms: list[PlatformOverview]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["period_start"] = _iso(self.period_start)
        data["period_end"] = _iso(self.period_end)
        for platform in data["platforms"]:
            for bucket in platform["trend"]:
                bucket["bucket_start"] = _iso(bucket["bucket_start"])
                bucket["bucket_end"] = _iso(bucket["bucket_end"])
        return data


@dataclass
class _PostRecord:
    published_at: datetime
    platform: str
    snapshots: list[Any]


# --------------------------------------------------------------------------
# Row helpers
# --------------------------------------------------------------------------


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _is_published(row: Mapping[str, Any]) -> bool:
    status = row.get("status")
    return isinstance(status, str) and status.strip().lower() == PUBLISHED_STATUS


def _normalize_platform(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip().lower() or None
    return None


def _platform_of(row: Mapping[str, Any]) -> str | None:
    platform = _normalize_platform(row.get("platform"))
    if platform is not None:
        return platform
    account = row.get("social_accounts")
    if isinstance(account, Mapping):
        return _normalize_platform(account.get("platform"))
    return None


def _snapshot_candidates(row: Mapping[str, Any]) -> list[Any]:
    raw = row.get("post_metrics")
    if raw is None:
        raw = row.get("metrics")
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


def _eligible_record(row: Any) -> _PostRecord | None:
    if not isinstance(row, Mapping) or not _is_published(row):
        return None
    published_at = parse_timestamp(row.get("published_at"))
    platform = _platform_of(row)
    if published_at is None or platform is None:
        return None
    return _PostRecord(published_at, platform, _snapshot_candidates(row))


def _conflict_rank(record: _PostRecord) -> tuple[datetime, str]:
    return (record.published_at, record.platform)


def _raw_metrics(candidate: Any) -> frozenset[str]:
    if isinstance(candidate, Mapping):
        return frozenset(m for m in METRICS if candidate.get(m) is not None)
    return frozenset(m for m in METRICS if getattr(candidate, m, None) is not None)


def _reported_metrics(
    candidates: list[Any],
    selected: MetricSnapshot | None,
) -> frozenset[str] | None:
    """Union of raw metrics over every candidate whose parsed snapshot is ``selected``.

    Equivalent snapshots are one reading, so availability does not depend on input
    order. Returns None (unknown) when ``selected`` is None or nothing matches.
    """
    if selected is None:
        return None
    matches = [
        _raw_metrics(candidate)
        for candidate in candidates
        if select_latest_snapshot([candidate]) == selected
    ]
    return frozenset().union(*matches) if matches else None


def _to_post_metrics(record: _PostRecord, tz: tzinfo) -> PostMetrics:
    snapshot = select_latest_snapshot(record.snapshots)
    engagement: EngagementRate | None = None
    reason: str | None = None

    if snapshot is None:
        reason = REASON_NO_VALID_SNAPSHOTS
    elif select_denominator(snapshot) is None:
        reason = REASON_NO_USABLE_DENOMINATOR
    else:
        engagement = calculate_engagement_result(snapshot)
        if engagement is None:
            reason = REASON_NO_FINITE_RATE

    return PostMetrics(
        platform=record.platform,
        local_date=record.published_at.astimezone(tz).date(),
        snapshot=snapshot,
        engagement=engagement,
        exclusion_reason=reason,
        reported_metrics=_reported_metrics(record.snapshots, snapshot),
    )


def _has_valid_snapshot(post: PostMetrics) -> bool:
    return is_valid_metric_snapshot(post.snapshot)


def _count_with_metrics(posts: Iterable[PostMetrics]) -> int:
    return sum(1 for post in posts if _has_valid_snapshot(post))


# --------------------------------------------------------------------------
# Post collection
# --------------------------------------------------------------------------


def build_post_metrics(
    rows: Iterable[Mapping[str, Any]] | None,
    tz: tzinfo = UTC,
) -> list[PostMetrics]:
    """Eligible, deduplicated posts with local date, latest snapshot and rate.

    ``tz`` is not validated here; ``calculate_dashboard_overview`` validates it
    through ``calculate_posting_habits`` before calling this function.
    """
    by_id: dict[Hashable, dict[str, _PostRecord]] = {}
    without_id: list[_PostRecord] = []

    for row in rows or []:
        record = _eligible_record(row)
        if record is None:
            continue

        key = _dedupe_key(row.get("id"))
        if key is None:
            without_id.append(record)
            continue

        platform_records = by_id.setdefault(key, {})
        current = platform_records.get(record.platform)
        if current is None:
            platform_records[record.platform] = record
            continue

        current.snapshots.extend(record.snapshots)
        current.published_at = min(current.published_at, record.published_at)

    winners = [min(group.values(), key=_conflict_rank) for group in by_id.values()]
    return [_to_post_metrics(record, tz) for record in [*winners, *without_id]]


# --------------------------------------------------------------------------
# Totals and engagement
# --------------------------------------------------------------------------


def _as_count(value: float) -> int | float:
    return int(value) if value.is_integer() else value


def _metric_total(values: Iterable[float | None]) -> MetricTotal:
    reported = [value for value in values if value is not None]
    if not reported:
        return MetricTotal(total=None, reporting_posts=0)
    try:
        total = math.fsum(reported)
    except (OverflowError, ValueError):
        total = math.inf
    return MetricTotal(
        total=_as_count(total) if math.isfinite(total) else None,
        reporting_posts=len(reported),
    )


def summarize_metric_totals(posts: Iterable[PostMetrics]) -> dict[str, MetricTotal]:
    """Per-metric totals over valid latest snapshots. Call with one platform's posts.

    Snapshots that fail ``is_valid_metric_snapshot`` (non-finite, negative,
    bool or string values) are skipped as a whole. A metric absent from the raw
    snapshot, or with unknown availability, is not reported and never becomes a zero.
    """
    valid = [post for post in posts if _has_valid_snapshot(post)]
    return {
        metric: _metric_total(
            getattr(post.snapshot, metric)
            for post in valid
            if post.reported_metrics is not None and metric in post.reported_metrics
        )
        for metric in METRICS
    }


def group_engagement(posts: Iterable[PostMetrics]) -> list[EngagementGroup]:
    """Mean post engagement rate per denominator source, in precedence order."""
    rates: dict[str, list[float]] = defaultdict(list)
    for post in posts:
        if post.engagement is not None:
            rates[post.engagement.denominator_source].append(post.engagement.rate)

    groups: list[EngagementGroup] = []
    for source in DENOMINATOR_SOURCES:
        values = rates.get(source, [])
        mean = safe_mean(values)
        if mean is not None:
            groups.append(
                EngagementGroup(
                    denominator_source=source,
                    analyzed_posts=len(values),
                    average_engagement_rate=round(mean, 2),
                )
            )
    return groups


def _insufficient_reason(posts: list[PostMetrics]) -> str:
    if not posts:
        return REASON_NO_ELIGIBLE_POSTS
    if not any(_has_valid_snapshot(post) for post in posts):
        return REASON_NO_VALID_SNAPSHOTS
    if any(post.exclusion_reason == REASON_NO_FINITE_RATE for post in posts):
        return REASON_NO_FINITE_RATE
    return REASON_NO_USABLE_DENOMINATOR


def summarize_engagement(posts: list[PostMetrics]) -> EngagementSummary:
    groups = group_engagement(posts)
    analyzed = sum(1 for post in posts if post.engagement is not None)
    if groups:
        return EngagementSummary(STATUS_OK, None, analyzed, groups)
    return EngagementSummary(STATUS_INSUFFICIENT, _insufficient_reason(posts), analyzed, groups)


# --------------------------------------------------------------------------
# Trend buckets
# --------------------------------------------------------------------------


def _in_period(day: date, start: date | None, end: date | None) -> bool:
    return (start is None or day >= start) and (end is None or day <= end)


def _validate_granularity(
    granularity: str,
    start: date | None = None,
    end: date | None = None,
) -> None:
    if granularity not in GRANULARITIES:
        raise ValueError("granularity must be 'day' or 'week'.")
    if (
        granularity == GRANULARITY_DAY
        and start is not None
        and end is not None
        and (end - start).days + 1 > MAX_DAILY_PERIOD_DAYS
    ):
        raise ValueError(
            f"Daily granularity is limited to periods of at most {MAX_DAILY_PERIOD_DAYS} days."
        )


def _bucket_key(day: date, granularity: str) -> date:
    if granularity == GRANULARITY_DAY:
        return day
    return day - timedelta(days=day.weekday())


def _bucket_ranges(
    start: date,
    end: date,
    granularity: str,
) -> list[tuple[date, date, date]]:
    """(key, bucket_start, bucket_end) covering [start, end], clipped to it."""
    length = 1 if granularity == GRANULARITY_DAY else 7
    ranges: list[tuple[date, date, date]] = []
    key = _bucket_key(start, granularity)
    while key <= end:
        last = key + timedelta(days=length - 1)
        ranges.append((key, max(key, start), min(last, end)))
        key += timedelta(days=length)
    return ranges


def build_trend(
    posts: Iterable[PostMetrics],
    period_start: date | None,
    period_end: date | None,
    granularity: Granularity = DEFAULT_GRANULARITY,
) -> list[TrendBucket]:
    """Zero-filled buckets over the period; posts outside it are ignored."""
    _validate_granularity(granularity, period_start, period_end)
    if period_start is None or period_end is None:
        return []

    grouped: dict[date, list[PostMetrics]] = defaultdict(list)
    for post in posts:
        if _in_period(post.local_date, period_start, period_end):
            grouped[_bucket_key(post.local_date, granularity)].append(post)

    return [
        TrendBucket(
            bucket_start=bucket_start,
            bucket_end=bucket_end,
            published_posts=len(grouped.get(key, [])),
            engagement=group_engagement(grouped.get(key, [])),
        )
        for key, bucket_start, bucket_end in _bucket_ranges(period_start, period_end, granularity)
    ]


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def _summarize_platform(
    platform: str,
    posts: list[PostMetrics],
    start: date | None,
    end: date | None,
    granularity: str,
) -> PlatformOverview:
    return PlatformOverview(
        platform=platform,
        published_posts=len(posts),
        posts_with_metrics=_count_with_metrics(posts),
        totals=summarize_metric_totals(posts),
        engagement=summarize_engagement(posts),
        trend=build_trend(posts, start, end, granularity),
    )


def _summarize_overview(
    posts: list[PostMetrics],
    platforms: list[PlatformOverview],
    total_days: int,
    rows_seen: int,
) -> OverviewSummary:
    if not platforms:
        status = STATUS_INSUFFICIENT
        reason = REASON_NO_POSTS if rows_seen == 0 else REASON_NO_ELIGIBLE_POSTS
    elif any(platform.engagement.status == STATUS_OK for platform in platforms):
        status, reason = STATUS_OK, None
    else:
        status, reason = STATUS_INSUFFICIENT, REASON_NO_PLATFORM_SUFFICIENT

    return OverviewSummary(
        status=status,
        reason=reason,
        published_posts=len(posts),
        active_posting_days=len({post.local_date for post in posts}),
        total_days=total_days,
        posts_with_metrics=_count_with_metrics(posts),
        platform_count=len(platforms),
    )


def calculate_dashboard_overview(
    posts: Iterable[Mapping[str, Any]] | None,
    period_start: datetime | date | None = None,
    period_end: datetime | date | None = None,
    tz: tzinfo = UTC,
    granularity: Granularity = DEFAULT_GRANULARITY,
) -> DashboardOverview:
    """Platform-separated dashboard metrics from already-fetched post rows.

    Args:
        posts: Post mappings (see module docstring). Callers are expected to
            have already restricted them to the workspace (and platform filter).
        period_start / period_end: Inclusive local-date bounds in `tz`. A
            missing bound is inferred from the eligible posts, as in
            ``calculate_posting_habits``.
        tz: ``datetime.tzinfo`` used for local publication dates and bucketing.
        granularity: "day" or "week" (default).
    """
    _validate_granularity(granularity)

    rows = list(posts or [])
    eligible = [row for row in rows if isinstance(row, Mapping) and _platform_of(row) is not None]

    habits = calculate_posting_habits(
        eligible,
        period_start=period_start,
        period_end=period_end,
        tz=tz,
    )
    start, end = habits.period_start, habits.period_end
    _validate_granularity(granularity, start, end)

    post_metrics = [
        post for post in build_post_metrics(eligible, tz) if _in_period(post.local_date, start, end)
    ]

    by_platform: dict[str, list[PostMetrics]] = defaultdict(list)
    for post in post_metrics:
        by_platform[post.platform].append(post)

    platforms = [
        _summarize_platform(name, by_platform[name], start, end, granularity)
        for name in sorted(by_platform)
    ]

    return DashboardOverview(
        period_start=start,
        period_end=end,
        granularity=granularity,
        overview=_summarize_overview(
            post_metrics, platforms, habits.consistency.total_days, len(eligible)
        ),
        platforms=platforms,
    )
