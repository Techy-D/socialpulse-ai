"""Evidence-backed strategy findings and actions (Day 7).

Pure layer over ``PostingHabits`` and ``PostingTimeAnalysis``. It does not
recalculate their metrics. Evidence paths are dot-separated keys and list
indexes into the matching input's ``to_dict()`` output.

Rules:
    * Habit findings are not split by platform, because the input is not.
    * Weekly findings use only weeks lying wholly inside the period, and need
      at least ``MIN_FULL_WEEKS`` of them.
    * A leading hour needs two qualifying hours in the same platform and
      denominator group, with the first strictly higher than the second.
      It describes an observed difference, not a cause.
    * Content-type counts never imply content performance.
    * Actions are ranked by priority, then action type, then id.
      Engagement rates never affect the order.

Both inputs should be built from the same posts and timezone. The engine
cannot verify this from their outputs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any

from app.analytics.posting_habits import UNKNOWN_POST_TYPE, PostingHabits
from app.analytics.posting_time_analysis import (
    REASON_NO_POSTS,
    REASON_NO_QUALIFYING_HOURS,
    STATUS_INSUFFICIENT,
    STATUS_OK,
    PostingTimeAnalysis,
)

STATUS_PARTIAL = "partial"

# Overall reasons
REASON_PARTIAL_EVIDENCE = "partial_evidence"
REASON_NO_DATA = "no_data"
REASON_INSUFFICIENT_EVIDENCE = "insufficient_evidence"

# Section and limitation reasons (others pass through from posting times)
REASON_INSUFFICIENT_HISTORY = "insufficient_history"
REASON_NO_COMPARABLE_HOURS = "no_comparable_hours"
REASON_SINGLE_QUALIFYING_HOUR = "single_qualifying_hour"
REASON_TIED_TOP_HOURS = "tied_top_hours"
REASON_HABITS_NOT_BY_PLATFORM = "habits_not_split_by_platform"
REASON_CONTENT_NOT_ANALYZED = "content_performance_not_analyzed"
REASON_UNKNOWN_POST_TYPES = "unknown_post_types"

MIN_FULL_WEEKS = 2

SOURCE_HABITS = "posting_habits"
SOURCE_TIMES = "posting_time_analysis"

PRIORITY_HIGH = "high"
PRIORITY_MEDIUM = "medium"
PRIORITY_LOW = "low"
_PRIORITY_ORDER = {PRIORITY_HIGH: 0, PRIORITY_MEDIUM: 1, PRIORITY_LOW: 2}

# Declaration order breaks ties between actions of equal priority.
_ACTION_PRIORITIES = {
    "fill_inactive_weeks": PRIORITY_HIGH,
    "restore_weekly_volume": PRIORITY_MEDIUM,
    "test_posting_hour": PRIORITY_MEDIUM,
    "record_metrics": PRIORITY_LOW,
    "build_hour_sample": PRIORITY_LOW,
    "label_post_types": PRIORITY_LOW,
}
_ACTION_ORDER = {code: index for index, code in enumerate(_ACTION_PRIORITIES)}


# --------------------------------------------------------------------------
# Result models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Evidence:
    source: str
    path: str
    value: Any


@dataclass(frozen=True)
class Finding:
    id: str
    code: str
    platform: str | None
    denominator_source: str | None
    summary: str
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class Limitation:
    id: str
    code: str
    platform: str | None
    denominator_source: str | None
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class Action:
    id: str
    code: str
    priority: str
    rank: int
    platform: str | None
    denominator_source: str | None
    title: str
    finding_ids: tuple[str, ...]
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class SectionStatus:
    status: str
    reason: str | None


@dataclass(frozen=True)
class StrategyAnalysis:
    status: str
    reason: str | None
    posting_habits: SectionStatus
    posting_times: SectionStatus
    strengths: tuple[Finding, ...]
    weaknesses: tuple[Finding, ...]
    limitations: tuple[Limitation, ...]
    actions: tuple[Action, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _evidence(source: str, data: dict[str, Any], *paths: str) -> tuple[Evidence, ...]:
    """Read each path from ``data`` so values always match the input."""
    items = []
    for path in paths:
        value: Any = data
        for key in path.split("."):
            value = value[int(key)] if isinstance(value, (list, tuple)) else value[key]
        items.append(Evidence(source, path, value))
    return tuple(items)


def _scoped_id(prefix: str, platform: str | None, denominator_source: str | None) -> str:
    return ".".join(part for part in (prefix, platform, denominator_source) if part)


@dataclass
class _Report:
    strengths: list[Finding] = field(default_factory=list)
    weaknesses: list[Finding] = field(default_factory=list)
    limitations: list[Limitation] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)

    def finding(
        self,
        kind: str,
        code: str,
        summary: str,
        evidence: tuple[Evidence, ...],
        platform: str | None = None,
        denominator_source: str | None = None,
    ) -> str:
        finding_id = _scoped_id(f"{kind}.{code}", platform, denominator_source)
        target = self.strengths if kind == "strength" else self.weaknesses
        target.append(Finding(finding_id, code, platform, denominator_source, summary, evidence))
        return finding_id

    def limitation(
        self,
        section: str,
        code: str,
        evidence: tuple[Evidence, ...],
        platform: str | None = None,
        denominator_source: str | None = None,
    ) -> None:
        limitation_id = _scoped_id(f"limitation.{section}.{code}", platform, denominator_source)
        self.limitations.append(
            Limitation(limitation_id, code, platform, denominator_source, evidence)
        )

    def action(
        self,
        code: str,
        title: str,
        evidence: tuple[Evidence, ...],
        finding_id: str | None = None,
        platform: str | None = None,
        denominator_source: str | None = None,
    ) -> None:
        self.actions.append(
            Action(
                id=_scoped_id(f"action.{code}", platform, denominator_source),
                code=code,
                priority=_ACTION_PRIORITIES[code],
                rank=0,  # assigned by ranked_actions()
                platform=platform,
                denominator_source=denominator_source,
                title=title,
                finding_ids=(finding_id,) if finding_id else (),
                evidence=evidence,
            )
        )

    def ranked_actions(self) -> tuple[Action, ...]:
        ordered = sorted(
            self.actions,
            key=lambda a: (_PRIORITY_ORDER[a.priority], _ACTION_ORDER[a.code], a.id),
        )
        return tuple(replace(action, rank=rank) for rank, action in enumerate(ordered, start=1))


# --------------------------------------------------------------------------
# Posting habits
# --------------------------------------------------------------------------


def _check_content_types(data: dict[str, Any], report: _Report) -> None:
    mix = data["content_type_mix"]
    if not mix:
        return
    report.limitation(
        "posting_habits",
        REASON_CONTENT_NOT_ANALYZED,
        _evidence(SOURCE_HABITS, data, "content_type_mix"),
    )
    for index, share in enumerate(mix):
        if share["post_type"] != UNKNOWN_POST_TYPE:
            continue
        evidence = _evidence(
            SOURCE_HABITS,
            data,
            f"content_type_mix.{index}.post_type",
            f"content_type_mix.{index}.count",
        )
        report.limitation("posting_habits", REASON_UNKNOWN_POST_TYPES, evidence)
        report.action(
            "label_post_types",
            f"Add a post type to the {share['count']} published post(s) missing one.",
            evidence,
        )


def _check_weekly_activity(data: dict[str, Any], full: list[int], report: _Report) -> None:
    weeks = data["weekly_trend"]
    inactive = [i for i in full if weeks[i]["post_count"] == 0]
    paths = [f"weekly_trend.{i}.{key}" for i in full for key in ("week_start", "post_count")]
    evidence = _evidence(SOURCE_HABITS, data, *paths)

    if not inactive:
        report.finding(
            "strength",
            "active_every_week",
            f"All {len(full)} complete weeks had at least one published post.",
            evidence,
        )
        return

    finding_id = report.finding(
        "weakness",
        "inactive_weeks",
        f"{len(inactive)} of {len(full)} complete weeks had no published posts.",
        evidence,
    )
    report.action(
        "fill_inactive_weeks",
        "Plan at least one post for every week.",
        evidence,
        finding_id,
    )


def _check_weekly_change(data: dict[str, Any], full: list[int], report: _Report) -> None:
    previous, latest = full[-2], full[-1]
    before = data["weekly_trend"][previous]["post_count"]
    after = data["weekly_trend"][latest]["post_count"]
    if before == after:
        return

    evidence = _evidence(
        SOURCE_HABITS,
        data,
        f"weekly_trend.{previous}.week_start",
        f"weekly_trend.{previous}.post_count",
        f"weekly_trend.{latest}.week_start",
        f"weekly_trend.{latest}.post_count",
    )
    if after > before:
        report.finding(
            "strength",
            "weekly_volume_up",
            f"Posts rose from {before} to {after} between the last two complete weeks.",
            evidence,
        )
        return

    finding_id = report.finding(
        "weakness",
        "weekly_volume_down",
        f"Posts fell from {before} to {after} between the last two complete weeks.",
        evidence,
    )
    report.action(
        "restore_weekly_volume",
        f"Review next week's plan: the last complete week had {after} post(s), down from {before}.",
        evidence,
        finding_id,
    )


def _analyze_habits(data: dict[str, Any], report: _Report) -> SectionStatus:
    total_path = "frequency.total_published_posts"
    if data["frequency"]["total_published_posts"] == 0:
        report.limitation(
            "posting_habits", REASON_NO_POSTS, _evidence(SOURCE_HABITS, data, total_path)
        )
        return SectionStatus(STATUS_INSUFFICIENT, REASON_NO_POSTS)

    report.limitation(
        "posting_habits",
        REASON_HABITS_NOT_BY_PLATFORM,
        _evidence(SOURCE_HABITS, data, total_path),
    )
    _check_content_types(data, report)

    # ISO date strings compare correctly as text.
    full = [
        index
        for index, week in enumerate(data["weekly_trend"])
        if week["week_start"] >= data["period_start"] and week["week_end"] <= data["period_end"]
    ]
    if len(full) < MIN_FULL_WEEKS:
        report.limitation(
            "posting_habits",
            REASON_INSUFFICIENT_HISTORY,
            _evidence(SOURCE_HABITS, data, "period_start", "period_end"),
        )
        return SectionStatus(STATUS_INSUFFICIENT, REASON_INSUFFICIENT_HISTORY)

    _check_weekly_activity(data, full, report)
    _check_weekly_change(data, full, report)
    return SectionStatus(STATUS_OK, None)


# --------------------------------------------------------------------------
# Posting times
# --------------------------------------------------------------------------


def _handle_insufficient_platform(data: dict[str, Any], index: int, report: _Report) -> None:
    item = data["platforms"][index]
    name, reason = item["platform"], item["reason"]
    evidence = _evidence(
        SOURCE_TIMES,
        data,
        *(
            f"platforms.{index}.{key}"
            for key in (
                "platform",
                "reason",
                "eligible_post_count",
                "analyzed_post_count",
                "minimum_sample_size",
            )
        ),
    )
    report.limitation("posting_times", reason, evidence, name)

    if reason == REASON_NO_QUALIFYING_HOURS:
        report.action(
            "build_hour_sample",
            f"On {name}, publish repeatedly in the same hour until at least "
            f"{item['minimum_sample_size']} posts share one metric basis.",
            evidence,
            platform=name,
        )
    else:
        report.action(
            "record_metrics",
            f"Record valid engagement metrics with reach, impressions or views for {name} posts.",
            evidence,
            platform=name,
        )


def _check_group(data: dict[str, Any], p_index: int, g_index: int, report: _Report) -> bool:
    """Handle one comparison group; True if it has a leading hour."""
    base = f"platforms.{p_index}.comparison_groups.{g_index}"
    group = data["platforms"][p_index]["comparison_groups"][g_index]
    name, source = group["platform"], group["denominator_source"]
    hours = group["recommendations"]
    identity = (f"{base}.platform", f"{base}.denominator_source")

    if group["status"] != STATUS_OK:
        evidence = _evidence(
            SOURCE_TIMES, data, *identity, f"{base}.reason", f"{base}.analyzed_post_count"
        )
        report.limitation("posting_times", group["reason"], evidence, name, source)
        return False

    compared = min(len(hours), 2)
    evidence = _evidence(
        SOURCE_TIMES,
        data,
        *identity,
        *(
            f"{base}.recommendations.{i}.{key}"
            for i in range(compared)
            for key in ("hour", "sample_count", "average_engagement_rate")
        ),
    )

    reason = None
    if compared < 2:
        reason = REASON_SINGLE_QUALIFYING_HOUR
    elif hours[0]["average_engagement_rate"] <= hours[1]["average_engagement_rate"]:
        reason = REASON_TIED_TOP_HOURS

    if reason:
        report.limitation("posting_times", reason, evidence, name, source)
        report.action(
            "build_hour_sample",
            f"On {name}, collect more {source}-based results across different hours "
            "before choosing a posting time.",
            evidence,
            platform=name,
            denominator_source=source,
        )
        return False

    top, second = hours[0], hours[1]
    finding_id = report.finding(
        "strength",
        "leading_posting_hour",
        f"On {name}, posts in the {top['hour']:02d}:00 hour averaged "
        f"{top['average_engagement_rate']}% engagement by {source}, compared with "
        f"{second['average_engagement_rate']}% in the {second['hour']:02d}:00 hour.",
        evidence,
        name,
        source,
    )
    report.action(
        "test_posting_hour",
        f"On {name}, schedule further posts in the {top['hour']:02d}:00 hour "
        "and check whether the observed difference holds.",
        evidence,
        finding_id,
        name,
        source,
    )
    return True


def _analyze_times(data: dict[str, Any], report: _Report) -> SectionStatus:
    if not data["platforms"]:
        report.limitation(
            "posting_times",
            data["reason"],
            _evidence(SOURCE_TIMES, data, "status", "reason"),
        )
        return SectionStatus(STATUS_INSUFFICIENT, data["reason"])

    has_leader = False
    for p_index, item in enumerate(data["platforms"]):
        if item["status"] != STATUS_OK:
            _handle_insufficient_platform(data, p_index, report)
            continue
        for g_index in range(len(item["comparison_groups"])):
            has_leader = _check_group(data, p_index, g_index, report) or has_leader

    if has_leader:
        return SectionStatus(STATUS_OK, None)
    reason = REASON_NO_COMPARABLE_HOURS if data["status"] == STATUS_OK else data["reason"]
    return SectionStatus(STATUS_INSUFFICIENT, reason)


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def analyze_strategy(habits: PostingHabits, posting_times: PostingTimeAnalysis) -> StrategyAnalysis:
    """Turn the two analytics results into findings and ranked actions."""
    habits_data = habits.to_dict()
    times_data = posting_times.to_dict()
    report = _Report()

    habits_status = _analyze_habits(habits_data, report)
    times_status = _analyze_times(times_data, report)

    ok_count = [habits_status.status, times_status.status].count(STATUS_OK)
    if ok_count == 2:
        status, reason = STATUS_OK, None
    elif ok_count == 1:
        status, reason = STATUS_PARTIAL, REASON_PARTIAL_EVIDENCE
    else:
        has_data = habits.frequency.total_published_posts > 0 or bool(posting_times.platforms)
        status = STATUS_INSUFFICIENT
        reason = REASON_INSUFFICIENT_EVIDENCE if has_data else REASON_NO_DATA

    return StrategyAnalysis(
        status=status,
        reason=reason,
        posting_habits=habits_status,
        posting_times=times_status,
        strengths=tuple(report.strengths),
        weaknesses=tuple(report.weaknesses),
        limitations=tuple(report.limitations),
        actions=report.ranked_actions(),
    )
