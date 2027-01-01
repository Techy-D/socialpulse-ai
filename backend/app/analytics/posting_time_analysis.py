"""Best posting-time analysis (Day 6).

Pure calculation layer: no FastAPI, Supabase, or third-party dependencies
(standard library only). Accepts already-fetched post rows (mappings) and
returns frozen dataclasses with a JSON-serializable ``to_dict()``.

Expected post row keys (extra keys are ignored):
    id, status, published_at, platform, post_metrics

    * ``platform`` may be a top-level string or nested as
      ``social_accounts: {"platform": ...}`` (as a Supabase join returns it).
      A usable top-level value wins. Platform names are trimmed and
      lower-cased; rows without a usable platform cannot be attributed and
      are excluded.
    * ``post_metrics`` is a list of snapshot mappings (a single mapping is
      also accepted). ``metrics`` is accepted as a fallback key. Each
      snapshot has: recorded_at, views, likes, comments, shares, reach,
      impressions.

Eligibility (same conventions as ``posting_habits``):
    * status "published" (case-insensitive) and a valid published_at.
    * Naive timestamps are assumed to be UTC.
    * The local posting hour (0-23) is taken after converting to ``tz``
      (default UTC).

Duplicates:
    * Rows are deduplicated by post id with the ``posting_habits`` id rules
      (nonblank strings and UUIDs, equivalent UUID forms equal; anything
      else means "no usable id" and is never deduplicated).
    * Snapshots from all eligible rows sharing an id are pooled, so joined
      rows that each carry one snapshot still resolve to one post.
    * If duplicate rows disagree, the earliest published_at wins, then the
      alphabetically smallest platform.

Snapshots:
    * Analytics uses successful snapshots with explicit availability metadata,
      a parseable recorded_at and finite, non-negative measured values.
      Missing/None metrics are allowed. Historical rows without metadata remain
      unknown, and provider errors do not displace successful observations.
    * Only the latest valid snapshot per post is used. Ties on recorded_at
      are broken deterministically by the larger metric tuple
      (views, reach, impressions, likes, comments, shares).
    * There is no fallback past the latest valid snapshot: if it has no
      usable denominator, the post is excluded rather than mixing in an
      older snapshot.

Directly constructed snapshots:
    * ``is_valid_metric_snapshot`` applies the same metric rules as raw
      mappings: every present metric must be a finite, non-negative
      int/float; None is allowed.
    * ``calculate_engagement_result`` returns None for an invalid snapshot
      as a whole, so a bad denominator never causes a fallback to a
      lower-precedence one.
    * ``select_denominator`` is a standalone selector, not a validator. It
      skips values that are not finite and positive, including ints too
      large to convert to float.

Engagement rate (per post):
    (likes + comments + shares) / denominator * 100
    denominator = reach if > 0, else impressions if > 0, else views if > 0.
    All three interaction counts must be available. Missing counts or no
    positive denominator mean no rate (the post is excluded).
    The denominator source ("reach", "impressions" or "views") is recorded
    with every rate. The source is chosen once, by precedence; if the
    resulting calculation is not finite, the post is excluded and the next
    denominator is NOT tried.

Non-finite guard:
    The sum of likes/comments/shares, the division, the multiplication by
    100 and the averaging are each checked. A post whose rate overflows or
    is otherwise not finite is excluded and never reaches a recommendation.
    Averages are computed without overflowing where the true mean is finite
    (see ``safe_mean``); an average that cannot be represented as a finite
    number never qualifies.

Comparison groups and ranking:
    * Rates computed from different denominator sources are not comparable.
      Posts are grouped by platform, then denominator source, then local
      hour. Rates from different platforms or different sources are never
      averaged, pooled to meet the minimum sample size, or ranked together.
    * Each (platform, source) group is ranked independently. An hour
      qualifies with at least ``min_sample_size`` rated posts in that
      group. Hours are ranked by average rate rounded to two decimals (so
      the order always matches the displayed values), descending, then hour
      ascending. The top three per group are returned.
    * Groups are listed in denominator precedence order (reach,
      impressions, views); platforms alphabetically.
    * Nothing is ever invented: unavailable data is reported as
      "insufficient_data" with a reason code.

Raises (analyze_posting_times):
    TypeError: tz is not a tzinfo, or min_sample_size is not an int.
    ValueError: tz cannot report a UTC offset, or min_sample_size < 1.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from typing import Any

# Shared conventions with posting_habits (same package).
from app.analytics.metric_snapshot import METRIC_FIELDS
from app.analytics.posting_habits import (
    _dedupe_key,
    _is_published,
    _validate_timezone,
    parse_timestamp,
)

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient_data"

REASON_NO_POSTS = "no_posts"
REASON_NO_ELIGIBLE_POSTS = "no_eligible_posts"
REASON_NO_VALID_SNAPSHOTS = "no_valid_metric_snapshots"
REASON_NO_USABLE_DENOMINATOR = "no_usable_denominator"
REASON_NO_FINITE_RATE = "no_finite_engagement_rate"
REASON_NO_QUALIFYING_HOURS = "no_qualifying_hours"
REASON_NO_PLATFORM_SUFFICIENT = "no_platform_has_sufficient_data"

SOURCE_REACH = "reach"
SOURCE_IMPRESSIONS = "impressions"
SOURCE_VIEWS = "views"
# Precedence order; also the output order of comparison groups.
DENOMINATOR_SOURCES = (SOURCE_REACH, SOURCE_IMPRESSIONS, SOURCE_VIEWS)

DEFAULT_MIN_SAMPLE_SIZE = 3
TOP_HOURS_PER_GROUP = 3


# --------------------------------------------------------------------------
# Result models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricSnapshot:
    """A validated snapshot with explicit availability and provenance."""

    recorded_at: datetime  # aware, UTC
    views: float | None
    likes: float | None
    comments: float | None
    shares: float | None
    reach: float | None
    impressions: float | None
    availability: Mapping[str, str] = field(
        default_factory=lambda: {name: "available" for name in METRIC_FIELDS}
    )
    status: str = "success"


@dataclass(frozen=True)
class EngagementRate:
    """A finite engagement rate (percent) and the denominator it used."""

    rate: float
    denominator_source: str


@dataclass(frozen=True)
class HourRecommendation:
    platform: str
    denominator_source: str
    rank: int
    hour: int
    sample_count: int
    average_engagement_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "denominator_source": self.denominator_source,
            "rank": self.rank,
            "hour": self.hour,
            "sample_count": self.sample_count,
            "average_engagement_rate": self.average_engagement_rate,
        }


@dataclass(frozen=True)
class ComparisonGroup:
    """One platform + denominator-source ranking. Never mixed with others."""

    platform: str
    denominator_source: str
    status: str
    reason: str | None
    minimum_sample_size: int
    analyzed_post_count: int
    recommendations: tuple[HourRecommendation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "denominator_source": self.denominator_source,
            "status": self.status,
            "reason": self.reason,
            "minimum_sample_size": self.minimum_sample_size,
            "analyzed_post_count": self.analyzed_post_count,
            "recommendations": [r.to_dict() for r in self.recommendations],
        }


@dataclass(frozen=True)
class PlatformPostingTime:
    platform: str
    status: str
    reason: str | None
    minimum_sample_size: int
    eligible_post_count: int
    analyzed_post_count: int
    comparison_groups: tuple[ComparisonGroup, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "status": self.status,
            "reason": self.reason,
            "minimum_sample_size": self.minimum_sample_size,
            "eligible_post_count": self.eligible_post_count,
            "analyzed_post_count": self.analyzed_post_count,
            "comparison_groups": [g.to_dict() for g in self.comparison_groups],
        }


@dataclass(frozen=True)
class PostingTimeAnalysis:
    status: str
    reason: str | None
    minimum_sample_size: int
    platforms: tuple[PlatformPostingTime, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "minimum_sample_size": self.minimum_sample_size,
            "platforms": [p.to_dict() for p in self.platforms],
        }


# --------------------------------------------------------------------------
# Metric parsing
# --------------------------------------------------------------------------


class _InvalidMetric(ValueError):
    """Raised internally when a metric value is not acceptable."""


def _metric_value(raw: Any) -> float | None:
    """Return a finite non-negative float, None if missing, else raise."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise _InvalidMetric("metric must be a number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise _InvalidMetric("metric is too large") from exc
    if not math.isfinite(value) or value < 0:
        raise _InvalidMetric("metric must be finite and non-negative")
    return value


def parse_metric_snapshot(raw: Any) -> MetricSnapshot | None:
    """Validate one raw snapshot; return None if it is not valid."""
    if not isinstance(raw, Mapping):
        return None
    recorded_at = parse_timestamp(raw.get("recorded_at"))
    if recorded_at is None:
        return None
    metadata = raw.get("metric_snapshot")
    if not isinstance(metadata, Mapping):
        status = "unknown"
        values = {}
        availability = {name: "unknown" for name in METRIC_FIELDS}
    else:
        status_value = metadata.get("status")
        status = status_value if isinstance(status_value, str) and status_value in {"success", "provider_error"} else "unknown"
        raw_values = metadata.get("values")
        raw_availability = metadata.get("availability")
        if not isinstance(raw_values, Mapping) or not isinstance(raw_availability, Mapping):
            return None
        values = raw_values
        availability = raw_availability

    def read_metric(name: str) -> float | None:
        if status != "success":
            return None
        if availability.get(name) != "available":
            return None
        return _metric_value(values.get(name))

    try:
        return MetricSnapshot(
            recorded_at=recorded_at,
            views=read_metric("views"),
            likes=read_metric("likes"),
            comments=read_metric("comments"),
            shares=read_metric("shares"),
            reach=read_metric("reach"),
            impressions=read_metric("impressions"),
            availability={name: str(availability.get(name, "unknown")) for name in METRIC_FIELDS},
            status=status,
        )
    except _InvalidMetric:
        return None


def _is_valid_metric_value(value: Any) -> bool:
    """True for None or a finite, non-negative int/float (bool rejected)."""
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:  # int too large for float
        return False


def is_valid_metric_snapshot(snapshot: Any) -> bool:
    """True if ``snapshot`` is a MetricSnapshot whose present metrics are
    all finite and non-negative."""
    if not isinstance(snapshot, MetricSnapshot):
        return False
    return all(
        _is_valid_metric_value(value)
        for value in (
            snapshot.views,
            snapshot.likes,
            snapshot.comments,
            snapshot.shares,
            snapshot.reach,
            snapshot.impressions,
        )
    )


def _low(value: float | None) -> float:
    return -1.0 if value is None else value


def _snapshot_order(snapshot: MetricSnapshot) -> tuple:
    """Order-independent key: latest recorded_at, then larger metrics."""
    return (
        snapshot.recorded_at,
        _low(snapshot.views),
        _low(snapshot.reach),
        _low(snapshot.impressions),
        _low(snapshot.likes),
        _low(snapshot.comments),
        _low(snapshot.shares),
    )


def select_latest_snapshot(raw_snapshots: Iterable[Any]) -> MetricSnapshot | None:
    """Return the latest successful, structurally valid snapshot for analytics.

    Unknown historical rows and provider errors remain inspectable via the parser
    but cannot displace a successful observation.
    """
    valid = [
        s for s in map(parse_metric_snapshot, raw_snapshots or [])
        if s is not None and s.status == "success" and is_valid_metric_snapshot(s)
    ]
    if not valid:
        return None
    return max(valid, key=_snapshot_order)


# --------------------------------------------------------------------------
# Engagement calculation
# --------------------------------------------------------------------------


def _is_positive_finite(value: float | None) -> bool:
    if value is None:
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:  # int too large for float
        return False


def select_denominator(snapshot: MetricSnapshot) -> tuple[str, float] | None:
    """Return (source, value) of the first finite, positive denominator.

    Precedence: reach, then impressions, then views. None if there is none.
    This is a selector only; it does not validate the rest of the snapshot.
    """
    candidates = (
        (SOURCE_REACH, snapshot.reach),
        (SOURCE_IMPRESSIONS, snapshot.impressions),
        (SOURCE_VIEWS, snapshot.views),
    )
    for source, value in candidates:
        if _is_positive_finite(value):
            return source, value
    return None


def calculate_engagement_result(snapshot: MetricSnapshot) -> EngagementRate | None:
    """Engagement rate in percent plus its denominator source.

    Returns None when the snapshot is invalid (see
    ``is_valid_metric_snapshot``), when there is no positive denominator,
    or when the summation, division or scaling is not finite. A rejected
    calculation never falls back to a lower-precedence denominator.
    """
    if not is_valid_metric_snapshot(snapshot):
        return None
    if any(value is None for value in (snapshot.likes, snapshot.comments, snapshot.shares)):
        return None
    choice = select_denominator(snapshot)
    if choice is None:
        return None
    source, denominator = choice
    try:
        engagement = snapshot.likes + snapshot.comments + snapshot.shares
        if not math.isfinite(engagement):
            return None
        rate = engagement / denominator * 100
    except (OverflowError, ZeroDivisionError, FloatingPointError):
        return None
    if not math.isfinite(rate):
        return None
    return EngagementRate(rate=rate, denominator_source=source)


def calculate_engagement_rate(snapshot: MetricSnapshot) -> float | None:
    """Engagement rate in percent, or None if unavailable or not finite.

    Denominator precedence: reach, then impressions, then views. Use
    ``calculate_engagement_result`` to also get the denominator source.
    """
    result = calculate_engagement_result(snapshot)
    return None if result is None else result.rate


def safe_mean(values: Iterable[float]) -> float | None:
    """Arithmetic mean that never returns a non-finite value.

    Returns None for empty input or when no finite mean exists. If the
    plain sum overflows, the mean is recomputed from values divided by the
    count, which is finite whenever the true mean is.
    """
    items = list(values)
    if not items:
        return None
    count = len(items)
    try:
        mean = math.fsum(items) / count
    except (OverflowError, ValueError):
        mean = math.inf
    if not math.isfinite(mean):
        try:
            mean = math.fsum(value / count for value in items)
        except (OverflowError, ValueError):
            return None
    return mean if math.isfinite(mean) else None


# --------------------------------------------------------------------------
# Row helpers
# --------------------------------------------------------------------------


def _normalize_platform(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned:
            return cleaned
    return None


def _extract_platform(row: Mapping[str, Any]) -> str | None:
    platform = _normalize_platform(row.get("platform"))
    if platform is not None:
        return platform
    account = row.get("social_accounts")
    if isinstance(account, Mapping):
        return _normalize_platform(account.get("platform"))
    return None


def _raw_snapshots(row: Mapping[str, Any]) -> list[Any]:
    raw = row.get("post_metrics")
    if raw is None:
        raw = row.get("metrics")
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


def _validate_min_sample_size(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("min_sample_size must be an integer.")
    if value < 1:
        raise ValueError("min_sample_size must be at least 1.")
    return value


@dataclass
class _Post:
    published_at: datetime
    platform: str
    snapshots: list[Any]


@dataclass
class _PlatformStats:
    eligible: int = 0
    with_snapshot: int = 0
    no_denominator: int = 0
    non_finite: int = 0
    analyzed: int = 0
    # denominator source -> local hour -> per-post rates
    hour_rates: dict[str, dict[int, list[float]]] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def _build_group(
    platform: str,
    source: str,
    hour_rates: dict[int, list[float]],
    min_sample_size: int,
) -> ComparisonGroup:
    qualifying: list[tuple[int, int, float]] = []
    for hour, rates in hour_rates.items():
        if len(rates) < min_sample_size:
            continue
        mean = safe_mean(rates)
        if mean is None:
            continue
        qualifying.append((hour, len(rates), round(mean, 2)))

    qualifying.sort(key=lambda item: (-item[2], item[0]))
    top = qualifying[:TOP_HOURS_PER_GROUP]

    return ComparisonGroup(
        platform=platform,
        denominator_source=source,
        status=STATUS_OK if top else STATUS_INSUFFICIENT,
        reason=None if top else REASON_NO_QUALIFYING_HOURS,
        minimum_sample_size=min_sample_size,
        analyzed_post_count=sum(len(rates) for rates in hour_rates.values()),
        recommendations=tuple(
            HourRecommendation(
                platform=platform,
                denominator_source=source,
                rank=rank,
                hour=hour,
                sample_count=count,
                average_engagement_rate=average,
            )
            for rank, (hour, count, average) in enumerate(top, start=1)
        ),
    )


def _build_platform_result(
    platform: str, stats: _PlatformStats, min_sample_size: int
) -> PlatformPostingTime:
    groups = tuple(
        _build_group(platform, source, stats.hour_rates[source], min_sample_size)
        for source in DENOMINATOR_SOURCES
        if source in stats.hour_rates
    )

    if any(group.status == STATUS_OK for group in groups):
        status, reason = STATUS_OK, None
    elif stats.with_snapshot == 0:
        status, reason = STATUS_INSUFFICIENT, REASON_NO_VALID_SNAPSHOTS
    elif stats.analyzed == 0:
        reason = REASON_NO_FINITE_RATE if stats.non_finite else REASON_NO_USABLE_DENOMINATOR
        status = STATUS_INSUFFICIENT
    else:
        status, reason = STATUS_INSUFFICIENT, REASON_NO_QUALIFYING_HOURS

    return PlatformPostingTime(
        platform=platform,
        status=status,
        reason=reason,
        minimum_sample_size=min_sample_size,
        eligible_post_count=stats.eligible,
        analyzed_post_count=stats.analyzed,
        comparison_groups=groups,
    )


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def analyze_posting_times(
    posts: Iterable[Mapping[str, Any]] | None,
    tz: tzinfo = UTC,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
) -> PostingTimeAnalysis:
    """Rank the best local posting hours per platform and denominator source.

    Args:
        posts: Post mappings (see module docstring).
        tz: Timezone used to extract the local posting hour (default UTC).
        min_sample_size: Minimum rated posts an hour needs to qualify,
            counted within one platform + denominator-source group.

    Raises:
        TypeError / ValueError: see module docstring.
    """
    tz = _validate_timezone(tz)
    min_sample_size = _validate_min_sample_size(min_sample_size)

    rows_seen = 0
    by_id: dict[Any, _Post] = {}
    without_id: list[_Post] = []

    for row in posts or []:
        rows_seen += 1
        if not isinstance(row, Mapping) or not _is_published(row):
            continue
        published_at = parse_timestamp(row.get("published_at"))
        if published_at is None:
            continue
        platform = _extract_platform(row)
        if platform is None:
            continue

        snapshots = _raw_snapshots(row)
        key = _dedupe_key(row.get("id"))
        if key is None:
            without_id.append(_Post(published_at, platform, snapshots))
            continue

        current = by_id.get(key)
        if current is None:
            by_id[key] = _Post(published_at, platform, snapshots)
            continue
        current.snapshots.extend(snapshots)
        if (published_at, platform) < (current.published_at, current.platform):
            current.published_at = published_at
            current.platform = platform

    stats_by_platform: dict[str, _PlatformStats] = {}
    for post in [*by_id.values(), *without_id]:
        stats = stats_by_platform.setdefault(post.platform, _PlatformStats())
        stats.eligible += 1

        snapshot = select_latest_snapshot(post.snapshots)
        if snapshot is None:
            continue
        stats.with_snapshot += 1

        if select_denominator(snapshot) is None:
            stats.no_denominator += 1
            continue
        engagement = calculate_engagement_result(snapshot)
        if engagement is None:
            stats.non_finite += 1
            continue

        hour = post.published_at.astimezone(tz).hour
        by_hour = stats.hour_rates.setdefault(engagement.denominator_source, {})
        by_hour.setdefault(hour, []).append(engagement.rate)
        stats.analyzed += 1

    platforms = tuple(
        _build_platform_result(name, stats_by_platform[name], min_sample_size)
        for name in sorted(stats_by_platform)
    )

    if not platforms:
        reason = REASON_NO_POSTS if rows_seen == 0 else REASON_NO_ELIGIBLE_POSTS
        return PostingTimeAnalysis(STATUS_INSUFFICIENT, reason, min_sample_size, platforms)
    if any(p.status == STATUS_OK for p in platforms):
        return PostingTimeAnalysis(STATUS_OK, None, min_sample_size, platforms)
    return PostingTimeAnalysis(
        STATUS_INSUFFICIENT, REASON_NO_PLATFORM_SUFFICIENT, min_sample_size, platforms
    )
