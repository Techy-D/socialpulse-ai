"""Posting-habit analytics calculations (Day 6).

Pure calculation layer: no FastAPI, Supabase, or third-party dependencies
(standard library only). Accepts already-fetched post rows (dicts) and
returns plain dataclasses.

Expected post row keys (extra keys such as metric snapshots are ignored):
    id, post_type (nullable), status (nullable), published_at (nullable)

Rules:
    * Only posts with status "published" (case-insensitive) and a valid
      published_at timestamp are counted.
    * Naive datetimes (including datetimes whose tzinfo returns no UTC
      offset) are assumed to be UTC.
    * Day/week bucketing happens in the supplied timezone (default UTC).
    * Weeks start on Monday (ISO).

Duplicate handling:
    * Rows are deduplicated by post id, so joined metric-snapshot rows
      count the post once.
    * Only rows that are themselves valid (published, parseable
      published_at) take part in deduplication.
    * Usable ids are limited to the supported database identifier types:
      nonblank strings and uuid.UUID objects. Missing, blank, and every
      other type (bool, int, float, list, dict, ...) mean "no usable id":
      the row is kept and never deduplicated.
    * UUID handling is consistent: a uuid.UUID object and a string that
      parses as the same UUID (any case, hyphenated or not) are the same
      id. Strings that are not UUIDs are compared exactly as given.
    * When several valid rows share the same id, the winner is chosen by
      a deterministic rule that does not depend on input order:
          1. earliest published_at,
          2. a known post_type is preferred over "unknown",
          3. alphabetically smallest normalized post_type.

Timezone validation:
    * calculate_posting_habits() validates `tz` up front. Any
      datetime.tzinfo instance that can report a UTC offset is accepted
      (e.g. timezone.utc, zoneinfo.ZoneInfo). Otherwise it raises
      TypeError (not a tzinfo instance) or ValueError (tzinfo cannot
      provide a UTC offset).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import pairwise
from statistics import median
from typing import Any
from uuid import UUID

PUBLISHED_STATUS = "published"
UNKNOWN_POST_TYPE = "unknown"
SECONDS_PER_HOUR = 3600.0
HOURS_PER_DAY = 24.0


# --------------------------------------------------------------------------
# Result models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PostingFrequency:
    total_published_posts: int
    avg_posts_per_day: float
    avg_posts_per_week: float


@dataclass(frozen=True)
class PostingConsistency:
    active_posting_days: int
    total_days: int
    consistency_percentage: float


@dataclass(frozen=True)
class ContentTypeShare:
    post_type: str
    count: int
    percentage: float


@dataclass(frozen=True)
class PostingGaps:
    gap_count: int
    average_gap_hours: float | None
    median_gap_hours: float | None
    longest_gap_hours: float | None
    average_gap_days: float | None
    median_gap_days: float | None
    longest_gap_days: float | None


@dataclass(frozen=True)
class WeeklyTrendPoint:
    week_start: date
    week_end: date
    post_count: int


@dataclass(frozen=True)
class PostingHabits:
    period_start: date | None
    period_end: date | None
    frequency: PostingFrequency
    consistency: PostingConsistency
    content_type_mix: list[ContentTypeShare] = field(default_factory=list)
    gaps: PostingGaps = field(default_factory=lambda: _empty_gaps())
    weekly_trend: list[WeeklyTrendPoint] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """JSON-friendly dict (dates serialized as ISO strings)."""
        data = asdict(self)
        data["period_start"] = _iso(self.period_start)
        data["period_end"] = _iso(self.period_end)
        for point in data["weekly_trend"]:
            point["week_start"] = _iso(point["week_start"])
            point["week_end"] = _iso(point["week_end"])
        return data


# --------------------------------------------------------------------------
# Parsing / filtering helpers
# --------------------------------------------------------------------------


def _iso(value: date | None) -> str | None:
    return value.isoformat() if isinstance(value, date) else value


def _ensure_aware(value: datetime) -> datetime:
    """Return an aware datetime; naive values are assumed to be UTC.

    A datetime is treated as naive when it has no tzinfo, or when its
    tzinfo exists but cannot produce a UTC offset (utcoffset() is None).
    """
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value


def parse_timestamp(value: Any) -> datetime | None:
    """Parse a datetime or ISO-8601 string into an aware UTC datetime.

    Returns None for missing/invalid values. Naive values are assumed UTC.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None

    return _ensure_aware(parsed).astimezone(UTC)


def normalize_post_type(value: Any) -> str:
    """Lower-case/trim post_type; null, blank, or non-string -> 'unknown'."""
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned:
            return cleaned
    return UNKNOWN_POST_TYPE


def _is_published(post: Mapping[str, Any]) -> bool:
    status = post.get("status")
    return isinstance(status, str) and status.strip().lower() == PUBLISHED_STATUS


def _to_local_date(moment: datetime, tz: tzinfo) -> date:
    return moment.astimezone(tz).date()


def _validate_timezone(tz: Any) -> tzinfo:
    """Return `tz` if it is a usable timezone object, else raise.

    Raises:
        TypeError: if `tz` is not a datetime.tzinfo instance.
        ValueError: if `tz` cannot provide a UTC offset or convert
            datetimes (e.g. a bare tzinfo base-class instance).
    """
    if not isinstance(tz, tzinfo):
        raise TypeError(
            "tz must be a datetime.tzinfo instance "
            f"(e.g. timezone.utc or ZoneInfo), got {type(tz).__name__}."
        )
    try:
        probe = datetime(2000, 1, 1, tzinfo=UTC)
        if probe.astimezone(tz).utcoffset() is None:
            raise ValueError("timezone returned no UTC offset")
    except Exception as exc:  # broken third-party tzinfo implementations
        raise ValueError("tz is not a usable timezone: it cannot provide a UTC offset.") from exc
    return tz


def _coerce_period_bound(value: datetime | date | None, tz: tzinfo) -> date | None:
    """Convert a period bound to a local calendar date.

    Datetimes are made aware first (naive -> UTC), then converted to `tz`.
    Plain dates are used as-is.
    """
    if value is None:
        return None
    if isinstance(value, datetime):  # check before date: datetime subclasses date
        return _ensure_aware(value).astimezone(tz).date()
    if isinstance(value, date):
        return value
    raise TypeError("Period bounds must be datetime or date objects.")


def _dedupe_key(value: Any) -> Hashable | None:
    """Return a dedupe key for a supported id, else None ('no usable id').

    Supported: nonblank strings and uuid.UUID objects. Everything else
    (None, blank strings, bool, int, float, list, dict, ...) returns None.

    A string that parses as a UUID is converted to uuid.UUID so that
    UUID objects and equivalent strings share one key. Other strings are
    used exactly as given.
    """
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return UUID(stripped)
        except ValueError:
            return value
    return None


@dataclass(frozen=True)
class _ValidPost:
    published_at: datetime  # aware, UTC
    local_date: date
    post_type: str


def _duplicate_rank(post: _ValidPost) -> tuple[datetime, bool, str]:
    """Order-independent rank used to pick one row among same-id duplicates.

    Lower is better: earliest published_at, then known type over
    'unknown', then alphabetically smallest post_type.
    """
    return (post.published_at, post.post_type == UNKNOWN_POST_TYPE, post.post_type)


def extract_valid_posts(
    posts: Iterable[Mapping[str, Any]],
    tz: tzinfo = UTC,
) -> list[_ValidPost]:
    """Keep only published posts with valid published_at; dedupe by id.

    See the module docstring for the id rules and the deterministic
    duplicate rule.
    """
    by_id: dict[Hashable, _ValidPost] = {}
    without_id: list[_ValidPost] = []

    for post in posts or []:
        if not isinstance(post, Mapping) or not _is_published(post):
            continue
        published_at = parse_timestamp(post.get("published_at"))
        if published_at is None:
            continue

        candidate = _ValidPost(
            published_at=published_at,
            local_date=_to_local_date(published_at, tz),
            post_type=normalize_post_type(post.get("post_type")),
        )

        key = _dedupe_key(post.get("id"))
        if key is None:
            without_id.append(candidate)
            continue

        current = by_id.get(key)
        if current is None or _duplicate_rank(candidate) < _duplicate_rank(current):
            by_id[key] = candidate

    valid = list(by_id.values()) + without_id
    valid.sort(key=lambda p: (p.published_at, p.post_type))
    return valid


def resolve_period(
    valid_posts: list[_ValidPost],
    period_start: date | None,
    period_end: date | None,
) -> tuple[date | None, date | None]:
    """Fill missing bounds from the data (first/last post date).

    Explicit bounds are always kept, even when there are no valid posts,
    so an explicit empty period still reports its real number of days.
    """
    start, end = period_start, period_end
    if valid_posts:
        if start is None:
            start = valid_posts[0].local_date
        if end is None:
            end = valid_posts[-1].local_date

    if start is not None and end is not None and start > end:
        raise ValueError("period_start must not be after period_end.")
    return start, end


def count_period_days(start: date | None, end: date | None) -> int:
    """Inclusive number of calendar days; 0 if the period is unknown."""
    if start is None or end is None:
        return 0
    return (end - start).days + 1


# --------------------------------------------------------------------------
# Calculations
# --------------------------------------------------------------------------


def _safe_div(numerator: float, denominator: float) -> float:
    return numerator / denominator if denominator else 0.0


def calculate_frequency(total_posts: int, total_days: int) -> PostingFrequency:
    per_day = _safe_div(total_posts, total_days)
    return PostingFrequency(
        total_published_posts=total_posts,
        avg_posts_per_day=round(per_day, 4),
        avg_posts_per_week=round(per_day * 7, 4),
    )


def calculate_consistency(valid_posts: list[_ValidPost], total_days: int) -> PostingConsistency:
    active_days = len({p.local_date for p in valid_posts})
    return PostingConsistency(
        active_posting_days=active_days,
        total_days=total_days,
        consistency_percentage=round(_safe_div(active_days, total_days) * 100, 2),
    )


def calculate_content_type_mix(valid_posts: list[_ValidPost]) -> list[ContentTypeShare]:
    total = len(valid_posts)
    counts = Counter(p.post_type for p in valid_posts)
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [
        ContentTypeShare(
            post_type=name,
            count=count,
            percentage=round(_safe_div(count, total) * 100, 2),
        )
        for name, count in ordered
    ]


def _empty_gaps() -> PostingGaps:
    return PostingGaps(
        gap_count=0,
        average_gap_hours=None,
        median_gap_hours=None,
        longest_gap_hours=None,
        average_gap_days=None,
        median_gap_days=None,
        longest_gap_days=None,
    )


def calculate_posting_gaps(valid_posts: list[_ValidPost]) -> PostingGaps:
    """Gaps between consecutive posts (by exact timestamp)."""
    if len(valid_posts) < 2:
        return _empty_gaps()

    gaps_hours = [
        (later.published_at - earlier.published_at).total_seconds() / SECONDS_PER_HOUR
        for earlier, later in pairwise(valid_posts)
    ]
    avg_h = sum(gaps_hours) / len(gaps_hours)
    med_h = median(gaps_hours)
    max_h = max(gaps_hours)

    return PostingGaps(
        gap_count=len(gaps_hours),
        average_gap_hours=round(avg_h, 2),
        median_gap_hours=round(med_h, 2),
        longest_gap_hours=round(max_h, 2),
        average_gap_days=round(avg_h / HOURS_PER_DAY, 2),
        median_gap_days=round(med_h / HOURS_PER_DAY, 2),
        longest_gap_days=round(max_h / HOURS_PER_DAY, 2),
    )


def _week_start(day: date) -> date:
    """Monday of the ISO week containing `day`."""
    return day - timedelta(days=day.weekday())


def calculate_weekly_trend(
    valid_posts: list[_ValidPost],
    period_start: date | None,
    period_end: date | None,
) -> list[WeeklyTrendPoint]:
    """Post counts per Monday-start week, including zero-post weeks."""
    if period_start is None or period_end is None:
        return []

    counts = Counter(_week_start(p.local_date) for p in valid_posts)
    current = _week_start(period_start)
    last = _week_start(period_end)

    trend: list[WeeklyTrendPoint] = []
    while current <= last:
        trend.append(
            WeeklyTrendPoint(
                week_start=current,
                week_end=current + timedelta(days=6),
                post_count=counts.get(current, 0),
            )
        )
        current += timedelta(days=7)
    return trend


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def calculate_posting_habits(
    posts: Iterable[Mapping[str, Any]],
    period_start: datetime | date | None = None,
    period_end: datetime | date | None = None,
    tz: tzinfo = UTC,
) -> PostingHabits:
    """Compute all posting-habit metrics from already-fetched post rows.

    Args:
        posts: Post dicts (id, post_type, status, published_at, ...).
            Ids are used for deduplication only when they are nonblank
            strings or uuid.UUID objects (see module docstring).
        period_start / period_end: Inclusive bounds of the selected period,
            interpreted as local calendar days in `tz`. Naive datetimes are
            treated as UTC. If a bound is omitted, it defaults to the
            first/last valid post date.
            With both bounds supplied and no matching posts, total_days is
            the real period length, all post metrics are 0, and the weekly
            trend contains zero-count weeks.
            With a missing bound and no valid posts, the period cannot be
            inferred, so total_days is 0 and all ratios are 0.
        tz: Timezone used for day/week bucketing (default UTC). Must be a
            datetime.tzinfo instance able to report a UTC offset, such as
            timezone.utc or zoneinfo.ZoneInfo("Asia/Kolkata").

    Raises:
        TypeError: if `tz` is not a datetime.tzinfo instance, or a period
            bound is not a date/datetime.
        ValueError: if `tz` cannot provide a UTC offset, or if
            period_start is after period_end.
    """
    tz = _validate_timezone(tz)

    start_bound = _coerce_period_bound(period_start, tz)
    end_bound = _coerce_period_bound(period_end, tz)
    if start_bound is not None and end_bound is not None and start_bound > end_bound:
        raise ValueError("period_start must not be after period_end.")

    valid_posts = extract_valid_posts(posts, tz)

    # Restrict to the selected period (inclusive, by local date).
    if start_bound is not None:
        valid_posts = [p for p in valid_posts if p.local_date >= start_bound]
    if end_bound is not None:
        valid_posts = [p for p in valid_posts if p.local_date <= end_bound]

    start, end = resolve_period(valid_posts, start_bound, end_bound)
    total_days = count_period_days(start, end)

    return PostingHabits(
        period_start=start,
        period_end=end,
        frequency=calculate_frequency(len(valid_posts), total_days),
        consistency=calculate_consistency(valid_posts, total_days),
        content_type_mix=calculate_content_type_mix(valid_posts),
        gaps=calculate_posting_gaps(valid_posts),
        weekly_trend=calculate_weekly_trend(valid_posts, start, end),
    )
