"""Unit tests for the pure best-posting-time analysis service."""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest

from app.analytics.posting_time_analysis import (
    ComparisonGroup,
    EngagementRate,
    HourRecommendation,
    MetricSnapshot,
    PlatformPostingTime,
    PostingTimeAnalysis,
    analyze_posting_times,
    calculate_engagement_rate,
    calculate_engagement_result,
    is_valid_metric_snapshot,
    parse_metric_snapshot,
    safe_mean,
    select_denominator,
    select_latest_snapshot,
)

KOLKATA = ZoneInfo("Asia/Kolkata")
MISSING = object()  # sentinel: omit a key from a generated row


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def snap(recorded_at="2024-01-02T00:00:00Z", **metrics):
    """Build a raw snapshot row. recorded_at=MISSING omits the key."""
    row = {} if recorded_at is MISSING else {"recorded_at": recorded_at}
    if any(metrics.get(name) is not None for name in ("likes", "comments", "shares")):
        # Synthetic rate fixtures explicitly measure omitted interaction counts as zero.
        for name in ("likes", "comments", "shares"):
            metrics.setdefault(name, 0)
    if metrics:
        row["metric_snapshot"] = {
            "status": "success",
            "values": {name: metrics.get(name) for name in ("views", "likes", "comments", "shares", "reach", "impressions")},
            "availability": {
                name: ("available" if metrics.get(name) is not None else "unavailable")
                for name in ("views", "likes", "comments", "shares", "reach", "impressions")
            },
        }
    row.update(metrics)
    return row


def make_post(
    post_id="p1",
    platform="youtube",
    published_at="2024-01-01T10:00:00Z",
    status="published",
    snapshots=None,
    **extra,
):
    """Build a post row. Pass MISSING to omit a key.

    snapshots=None gives one default snapshot (views=100, likes=10 -> 10%).
    """
    row = {
        "id": post_id,
        "platform": platform,
        "published_at": published_at,
        "status": status,
    }
    row = {key: value for key, value in row.items() if value is not MISSING}
    if snapshots is None:
        row["post_metrics"] = [snap(views=100, likes=10)]
    elif snapshots is not MISSING:
        row["post_metrics"] = snapshots
    row.update(extra)
    return row


def hour_posts(hour, rates, platform="youtube", day="2024-01-01", source="views"):
    """One post per rate at the given UTC hour.

    The snapshot uses ``source`` as the only denominator (value 100), so the
    engagement rate equals the likes value.
    """
    return [
        make_post(
            post_id=f"{platform}-{source}-{day}-{hour}-{index}",
            platform=platform,
            published_at=f"{day}T{hour:02d}:15:00Z",
            snapshots=[snap(**{source: 100, "likes": rate})],
        )
        for index, rate in enumerate(rates)
    ]


def run(posts, **kwargs):
    kwargs.setdefault("min_sample_size", 1)
    return analyze_posting_times(posts, **kwargs)


def platform_of(result, name):
    return next(p for p in result.platforms if p.platform == name)


def group_of(platform_result, source="views"):
    return next(g for g in platform_result.comparison_groups if g.denominator_source == source)


def recs(target):
    """Recommendations of a group, or of all groups of a platform (flattened)."""
    if hasattr(target, "comparison_groups"):
        return [r for g in target.comparison_groups for r in g.recommendations]
    return list(target.recommendations)


def hours(target):
    return [r.hour for r in recs(target)]


def rates(target):
    return [r.average_engagement_rate for r in recs(target)]


def single_rate(posts, **kwargs):
    """Run and return the only recommendation's average rate."""
    result = run(posts, **kwargs)
    [rec] = recs(platform_of(result, "youtube"))
    return rec.average_engagement_rate


class _NoOffsetTZ(tzinfo):
    def utcoffset(self, dt):
        return None

    def dst(self, dt):
        return None

    def tzname(self, dt):
        return None


# --------------------------------------------------------------------------
# Timezone conversion
# --------------------------------------------------------------------------


class TestTimezone:
    def test_default_timezone_is_utc(self):
        result = run([make_post(published_at="2024-01-01T20:00:00Z")])
        assert hours(platform_of(result, "youtube")) == [20]

    def test_zoneinfo_conversion_rolls_into_next_day(self):
        # 20:00Z is 01:30 the next day in Asia/Kolkata
        result = run([make_post(published_at="2024-01-01T20:00:00Z")], tz=KOLKATA)
        assert hours(platform_of(result, "youtube")) == [1]

    def test_half_hour_offset_can_land_on_midnight(self):
        result = run([make_post(published_at="2024-01-01T18:30:00Z")], tz=KOLKATA)
        assert hours(platform_of(result, "youtube")) == [0]

    def test_fixed_offset_timezone(self):
        tz = timezone(timedelta(hours=-5))
        result = run([make_post(published_at="2024-01-01T03:00:00Z")], tz=tz)
        assert hours(platform_of(result, "youtube")) == [22]

    def test_offset_timestamp_string_is_converted(self):
        # 23:30-05:00 is 04:30Z
        post = make_post(published_at="2024-01-01T23:30:00-05:00")
        assert hours(platform_of(run([post]), "youtube")) == [4]
        assert hours(platform_of(run([post], tz=KOLKATA), "youtube")) == [10]

    def test_naive_timestamp_is_treated_as_utc(self):
        result = run([make_post(published_at="2024-01-01T10:00:00")])
        assert hours(platform_of(result, "youtube")) == [10]

    def test_aware_datetime_object(self):
        post = make_post(published_at=datetime(2024, 1, 1, 10, 0, tzinfo=KOLKATA))
        assert hours(platform_of(run([post]), "youtube")) == [4]

    def test_minutes_and_seconds_do_not_change_hour(self):
        result = run([make_post(published_at="2024-01-01T10:59:59Z")])
        assert hours(platform_of(result, "youtube")) == [10]

    def test_timezone_changes_hour_grouping(self):
        posts = [
            make_post("a", published_at="2024-01-01T10:00:00Z"),
            make_post("b", published_at="2024-01-01T20:00:00Z"),
        ]
        assert sorted(hours(platform_of(run(posts), "youtube"))) == [10, 20]
        assert sorted(hours(platform_of(run(posts, tz=KOLKATA), "youtube"))) == [1, 15]

    @pytest.mark.parametrize("bad_tz", ["UTC", None, 5, [], {}])
    def test_non_tzinfo_raises_type_error(self, bad_tz):
        with pytest.raises(TypeError, match="tz"):
            analyze_posting_times([make_post()], tz=bad_tz)

    @pytest.mark.parametrize("bad_tz", [tzinfo(), _NoOffsetTZ()])
    def test_unusable_tzinfo_raises_value_error(self, bad_tz):
        with pytest.raises(ValueError, match="tz"):
            analyze_posting_times([make_post()], tz=bad_tz)

    def test_timezone_validated_for_empty_input(self):
        with pytest.raises(TypeError):
            analyze_posting_times([], tz="UTC")


# --------------------------------------------------------------------------
# Post filtering
# --------------------------------------------------------------------------


class TestPostFiltering:
    def test_only_published_posts_are_analyzed_case_insensitively(self):
        posts = [
            make_post("a", status="published"),
            make_post("b", status="Published"),
            make_post("c", status="  PUBLISHED  "),
            make_post("d", status="draft"),
            make_post("e", status="scheduled"),
            make_post("f", status=None),
            make_post("g", status=MISSING),
            make_post("h", status=123),
        ]
        platform = platform_of(run(posts), "youtube")
        assert platform.eligible_post_count == 3

    @pytest.mark.parametrize("published_at", [MISSING, None, "", "   ", "garbage", 42])
    def test_missing_or_invalid_timestamps_are_excluded(self, published_at):
        result = run([make_post(published_at=published_at)])
        assert result.platforms == ()
        assert result.status == "insufficient_data"
        assert result.reason == "no_eligible_posts"

    @pytest.mark.parametrize("platform", [MISSING, None, "", "   ", 5])
    def test_posts_without_usable_platform_are_excluded(self, platform):
        result = run([make_post(platform=platform)])
        assert result.platforms == ()
        assert result.reason == "no_eligible_posts"

    def test_platform_is_trimmed_and_lowercased(self):
        posts = [make_post("a", platform="YouTube"), make_post("b", platform=" youtube ")]
        result = run(posts)
        assert [p.platform for p in result.platforms] == ["youtube"]
        assert platform_of(result, "youtube").eligible_post_count == 2

    def test_nested_social_accounts_platform_is_used(self):
        post = make_post(platform=MISSING, social_accounts={"platform": "YouTube"})
        assert [p.platform for p in run([post]).platforms] == ["youtube"]

    def test_top_level_platform_wins_over_nested(self):
        post = make_post(platform="instagram", social_accounts={"platform": "youtube"})
        assert [p.platform for p in run([post]).platforms] == ["instagram"]

    def test_blank_top_level_platform_falls_back_to_nested(self):
        post = make_post(platform="  ", social_accounts={"platform": "tiktok"})
        assert [p.platform for p in run([post]).platforms] == ["tiktok"]

    def test_non_mapping_rows_are_skipped(self):
        rows = ["text", None, 5, [], make_post("ok")]
        assert platform_of(run(rows), "youtube").eligible_post_count == 1

    def test_only_malformed_rows_report_no_eligible_posts(self):
        result = run(["text", None, 5])
        assert result.reason == "no_eligible_posts"

    def test_generator_input_is_supported(self):
        rows = (make_post(f"p{i}") for i in range(3))
        assert platform_of(run(rows), "youtube").eligible_post_count == 3

    def test_unpublished_rows_do_not_contribute_snapshots(self):
        posts = [
            make_post("same", snapshots=[snap("2024-01-02T00:00:00Z", views=100, likes=10)]),
            make_post(
                "same",
                status="draft",
                snapshots=[snap("2024-01-09T00:00:00Z", views=100, likes=99)],
            ),
        ]
        assert single_rate(posts) == pytest.approx(10.0)


# --------------------------------------------------------------------------
# Latest snapshot selection and duplicates
# --------------------------------------------------------------------------


class TestSnapshotSelection:
    OLD = "2024-01-02T00:00:00Z"
    NEW = "2024-01-05T00:00:00Z"

    def _snapshots(self):
        return [snap(self.OLD, views=100, likes=50), snap(self.NEW, views=100, likes=10)]

    def test_latest_snapshot_is_used(self):
        assert single_rate([make_post(snapshots=self._snapshots())]) == pytest.approx(10.0)

    def test_selection_is_independent_of_snapshot_order(self):
        reversed_snaps = list(reversed(self._snapshots()))
        assert single_rate([make_post(snapshots=reversed_snaps)]) == pytest.approx(10.0)

    def test_historical_snapshots_are_not_counted_separately(self):
        snapshots = [snap(f"2024-01-0{d}T00:00:00Z", views=100, likes=d) for d in range(2, 8)]
        result = run([make_post(snapshots=snapshots)])
        [rec] = recs(platform_of(result, "youtube"))
        assert rec.sample_count == 1
        assert rec.average_engagement_rate == pytest.approx(7.0)

    def test_invalid_latest_snapshot_falls_back_to_latest_valid(self):
        snapshots = [snap(self.OLD, views=100, likes=20), snap(self.NEW, views=100, likes=-5)]
        assert single_rate([make_post(snapshots=snapshots)]) == pytest.approx(20.0)

    @pytest.mark.parametrize("recorded_at", [MISSING, None, "", "garbage", 5])
    def test_snapshot_with_invalid_recorded_at_is_ignored(self, recorded_at):
        snapshots = [
            snap(recorded_at, views=100, likes=90),
            snap(self.OLD, views=100, likes=10),
        ]
        assert single_rate([make_post(snapshots=snapshots)]) == pytest.approx(10.0)

    def test_latest_valid_snapshot_without_denominator_is_not_replaced_by_older(self):
        snapshots = [snap(self.OLD, views=100, likes=20), snap(self.NEW, views=0, likes=5)]
        platform = platform_of(run([make_post(snapshots=snapshots)]), "youtube")
        assert platform.status == "insufficient_data"
        assert platform.reason == "no_usable_denominator"
        assert platform.analyzed_post_count == 0

    def test_equal_recorded_at_prefers_larger_metrics_deterministically(self):
        a = snap(self.NEW, views=100, likes=10)
        b = snap(self.NEW, views=100, likes=30)
        assert single_rate([make_post(snapshots=[a, b])]) == pytest.approx(30.0)
        assert single_rate([make_post(snapshots=[b, a])]) == pytest.approx(30.0)

    def test_equal_recorded_at_prefers_larger_views_first(self):
        a = snap(self.NEW, views=100, likes=10)
        b = snap(self.NEW, views=200, likes=10)
        assert single_rate([make_post(snapshots=[a, b])]) == pytest.approx(5.0)
        assert single_rate([make_post(snapshots=[b, a])]) == pytest.approx(5.0)

    def test_aware_offset_recorded_at_is_compared_in_utc(self):
        earlier = snap("2024-01-02T10:00:00+05:30", views=100, likes=40)  # 04:30Z
        later = snap("2024-01-02T05:00:00Z", views=100, likes=10)
        assert single_rate([make_post(snapshots=[earlier, later])]) == pytest.approx(10.0)

    def test_single_mapping_snapshot_is_accepted(self):
        post = make_post(snapshots=snap(views=100, likes=25))
        assert single_rate([post]) == pytest.approx(25.0)

    def test_metrics_key_is_accepted_as_fallback(self):
        post = make_post(snapshots=MISSING, metrics=[snap(views=100, likes=25)])
        assert single_rate([post]) == pytest.approx(25.0)

    def test_none_post_metrics_falls_back_to_metrics_key(self):
        post = make_post(snapshots=MISSING, post_metrics=None, metrics=[snap(views=100, likes=25)])
        assert single_rate([post]) == pytest.approx(25.0)

    @pytest.mark.parametrize("snapshots", [[], MISSING, None, "text", 5, {}])
    def test_missing_or_malformed_snapshot_containers(self, snapshots):
        post = make_post(snapshots=snapshots if snapshots is not None else MISSING)
        if snapshots is None:
            post["post_metrics"] = None
        platform = platform_of(run([post]), "youtube")
        assert platform.status == "insufficient_data"
        assert platform.reason == "no_valid_metric_snapshots"
        assert platform.eligible_post_count == 1
        assert platform.analyzed_post_count == 0
        assert platform.comparison_groups == ()

    def test_non_mapping_snapshot_entries_are_ignored(self):
        snapshots = ["text", None, 5, [], snap(views=100, likes=10)]
        assert single_rate([make_post(snapshots=snapshots)]) == pytest.approx(10.0)


class TestDuplicateHandling:
    def test_exact_duplicate_snapshots_count_once(self):
        s = snap(views=100, likes=10)
        result = run([make_post(snapshots=[s, dict(s), dict(s)])])
        [rec] = recs(platform_of(result, "youtube"))
        assert rec.sample_count == 1

    def test_duplicate_post_rows_pool_snapshots_and_use_latest(self):
        posts = [
            make_post("dup", snapshots=[snap("2024-01-02T00:00:00Z", views=100, likes=10)]),
            make_post("dup", snapshots=[snap("2024-01-03T00:00:00Z", views=100, likes=30)]),
        ]
        result = run(posts)
        platform = platform_of(result, "youtube")
        assert platform.eligible_post_count == 1
        [rec] = recs(platform)
        assert rec.sample_count == 1
        assert rec.average_engagement_rate == pytest.approx(30.0)

    def test_pooling_is_independent_of_row_order(self):
        posts = [
            make_post("dup", snapshots=[snap("2024-01-02T00:00:00Z", views=100, likes=10)]),
            make_post("dup", snapshots=[snap("2024-01-03T00:00:00Z", views=100, likes=30)]),
        ]
        assert single_rate(list(reversed(posts))) == pytest.approx(30.0)

    def test_uuid_object_and_string_forms_are_one_post(self):
        u = uuid.UUID("12345678-1234-5678-1234-567812345678")
        posts = [make_post(u), make_post(str(u).upper()), make_post(u.hex)]
        assert platform_of(run(posts), "youtube").eligible_post_count == 1

    def test_non_uuid_strings_are_compared_exactly(self):
        posts = [make_post("abc"), make_post("ABC")]
        assert platform_of(run(posts), "youtube").eligible_post_count == 2

    @pytest.mark.parametrize("bad_id", [MISSING, None, "", "  ", True, 1, 1.5, [], {}])
    def test_unusable_ids_are_not_deduplicated(self, bad_id):
        posts = [make_post(bad_id), make_post(bad_id)]
        assert platform_of(run(posts), "youtube").eligible_post_count == 2

    def test_duplicate_rows_use_earliest_published_at_for_hour(self):
        posts = [
            make_post("dup", published_at="2024-01-01T20:00:00Z"),
            make_post("dup", published_at="2024-01-01T08:00:00Z"),
        ]
        assert hours(platform_of(run(posts), "youtube")) == [8]
        assert hours(platform_of(run(list(reversed(posts))), "youtube")) == [8]

    def test_duplicate_rows_with_conflicting_platforms_resolve_deterministically(self):
        posts = [
            make_post("dup", platform="youtube"),
            make_post("dup", platform="instagram"),
        ]
        for ordered in (posts, list(reversed(posts))):
            result = run(ordered)
            assert [p.platform for p in result.platforms] == ["instagram"]


# --------------------------------------------------------------------------
# Metric validation
# --------------------------------------------------------------------------

METRIC_FIELDS = ["views", "likes", "comments", "shares", "reach", "impressions"]
BAD_VALUES = [
    -1,
    -0.5,
    True,
    False,
    float("nan"),
    float("inf"),
    float("-inf"),
    "5",
    [],
    {},
    10**400,
]


class TestMetricValidation:
    @pytest.mark.parametrize("field_name", METRIC_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_VALUES)
    def test_invalid_metric_invalidates_snapshot(self, field_name, bad_value):
        metrics = {"views": 100, "likes": 10}
        metrics[field_name] = bad_value
        platform = platform_of(run([make_post(snapshots=[snap(**metrics)])]), "youtube")
        assert platform.status == "insufficient_data"
        assert platform.reason == "no_valid_metric_snapshots"

    @pytest.mark.parametrize("bad_value", BAD_VALUES)
    def test_parse_metric_snapshot_rejects_invalid_values(self, bad_value):
        assert parse_metric_snapshot(snap(views=100, likes=bad_value)) is None

    def test_parse_metric_snapshot_accepts_valid_values(self):
        parsed = parse_metric_snapshot(
            snap("2024-01-02T05:30:00+05:30", views=100, likes=1, comments=2.5, shares=0)
        )
        assert isinstance(parsed, MetricSnapshot)
        assert parsed.recorded_at == datetime(2024, 1, 2, 0, 0, tzinfo=UTC)
        assert (parsed.views, parsed.likes, parsed.comments, parsed.shares) == (
            100.0,
            1.0,
            2.5,
            0.0,
        )
        assert parsed.reach is None and parsed.impressions is None

    @pytest.mark.parametrize("raw", [None, "text", 5, [], {}])
    def test_parse_metric_snapshot_rejects_non_snapshots(self, raw):
        assert parse_metric_snapshot(raw) is None

    def test_missing_engagement_values_do_not_create_a_zero_rate(self):
        result = run([make_post(snapshots=[snap(views=100)])], min_sample_size=1)
        assert not recs(platform_of(result, "youtube"))

    def test_none_metrics_are_treated_as_unavailable(self):
        s = snap(views=100, likes=None, comments=None, shares=None, reach=None, impressions=None)
        result = run([make_post(snapshots=[s])], min_sample_size=1)
        assert not recs(platform_of(result, "youtube"))

    def test_zero_values_are_valid(self):
        s = snap(views=100, likes=0, comments=0, shares=0, reach=0, impressions=0)
        assert single_rate([make_post(snapshots=[s])]) == pytest.approx(0.0)

    def test_float_metrics_are_accepted(self):
        assert single_rate([make_post(snapshots=[snap(views=100, likes=2.5)])]) == pytest.approx(
            2.5
        )

    def test_youtube_style_snapshot_without_shares_is_incomplete(self):
        s = snap(views=200, likes=10, comments=10, shares=None)
        assert calculate_engagement_rate(parse_metric_snapshot(s)) is None


# --------------------------------------------------------------------------
# Denominator precedence and per-post engagement rate
# --------------------------------------------------------------------------


def rate_of(**metrics):
    return calculate_engagement_rate(parse_metric_snapshot(snap(**metrics)))


class TestEngagementRate:
    def test_formula_sums_likes_comments_and_shares(self):
        assert rate_of(reach=200, likes=10, comments=5, shares=5) == pytest.approx(10.0)

    def test_reach_has_precedence(self):
        assert rate_of(reach=200, impressions=400, views=100, likes=20) == pytest.approx(10.0)

    @pytest.mark.parametrize("reach", [0, None])
    def test_impressions_used_when_reach_not_positive(self, reach):
        assert rate_of(reach=reach, impressions=400, views=100, likes=20) == pytest.approx(5.0)

    @pytest.mark.parametrize("impressions", [0, None])
    def test_views_used_when_reach_and_impressions_not_positive(self, impressions):
        assert rate_of(reach=0, impressions=impressions, views=50, likes=20) == pytest.approx(40.0)

    def test_views_only(self):
        assert rate_of(views=100, likes=20) == pytest.approx(20.0)

    @pytest.mark.parametrize(
        "metrics",
        [
            {"likes": 5},
            {"views": 0, "likes": 5},
            {"reach": 0, "impressions": 0, "views": 0, "likes": 5},
            {"reach": None, "impressions": None, "views": None, "likes": 5},
        ],
    )
    def test_no_positive_denominator_returns_none(self, metrics):
        assert rate_of(**metrics) is None
        assert select_denominator(parse_metric_snapshot(snap(**metrics))) is None

    def test_posts_without_denominator_report_insufficient_data(self):
        platform = platform_of(run([make_post(snapshots=[snap(likes=5, views=0)])]), "youtube")
        assert platform.status == "insufficient_data"
        assert platform.reason == "no_usable_denominator"
        assert platform.eligible_post_count == 1
        assert platform.analyzed_post_count == 0
        assert platform.comparison_groups == ()

    def test_posts_without_denominator_are_excluded_from_averages(self):
        posts = [
            make_post("a", snapshots=[snap(views=100, likes=10)]),
            make_post("b", snapshots=[snap(views=0, likes=500)]),
        ]
        result = run(posts)
        platform = platform_of(result, "youtube")
        [rec] = recs(platform)
        assert rec.sample_count == 1
        assert rec.average_engagement_rate == pytest.approx(10.0)
        assert platform.eligible_post_count == 2
        assert platform.analyzed_post_count == 1

    def test_select_latest_snapshot_helper(self):
        picked = select_latest_snapshot(
            [snap("2024-01-02T00:00:00Z", likes=1), snap("2024-01-03T00:00:00Z", likes=2)]
        )
        assert picked is not None and picked.likes == 2.0
        assert select_latest_snapshot([]) is None
        assert select_latest_snapshot(None) is None
        assert select_latest_snapshot(["bad"]) is None


# --------------------------------------------------------------------------
# Denominator sources
# --------------------------------------------------------------------------


class TestDenominatorSources:
    @pytest.mark.parametrize(
        "metrics,source",
        [
            ({"reach": 200, "impressions": 400, "views": 100, "likes": 20}, "reach"),
            ({"reach": 0, "impressions": 400, "views": 100, "likes": 20}, "impressions"),
            ({"impressions": 400, "views": 100, "likes": 20}, "impressions"),
            ({"reach": 0, "impressions": 0, "views": 100, "likes": 20}, "views"),
            ({"views": 100, "likes": 20}, "views"),
        ],
    )
    def test_source_follows_precedence_and_is_reported(self, metrics, source):
        parsed = parse_metric_snapshot(snap(**metrics))
        assert select_denominator(parsed)[0] == source

        result = calculate_engagement_result(parsed)
        assert isinstance(result, EngagementRate)
        assert result.denominator_source == source
        assert result.rate == calculate_engagement_rate(parsed)

        platform = platform_of(run([make_post(snapshots=[snap(**metrics)])]), "youtube")
        assert [g.denominator_source for g in platform.comparison_groups] == [source]
        assert [r.denominator_source for r in recs(platform)] == [source]

    def test_no_result_without_denominator(self):
        parsed = parse_metric_snapshot(snap(likes=5))
        assert calculate_engagement_result(parsed) is None

    def test_source_comes_from_latest_valid_snapshot(self):
        snapshots = [
            snap("2024-01-02T00:00:00Z", reach=100, likes=50),
            snap("2024-01-05T00:00:00Z", views=100, likes=10),
        ]
        platform = platform_of(run([make_post(snapshots=snapshots)]), "youtube")
        assert [g.denominator_source for g in platform.comparison_groups] == ["views"]
        assert rates(platform) == [pytest.approx(10.0)]

    def test_sources_are_ranked_separately(self):
        posts = hour_posts(9, [50], source="views") + hour_posts(10, [5], source="reach")
        platform = platform_of(run(posts), "youtube")
        reach = group_of(platform, "reach")
        views = group_of(platform, "views")
        assert [(r.hour, r.rank) for r in reach.recommendations] == [(10, 1)]
        assert [(r.hour, r.rank) for r in views.recommendations] == [(9, 1)]
        assert rates(reach) == [pytest.approx(5.0)]
        assert rates(views) == [pytest.approx(50.0)]

    def test_same_hour_different_sources_are_not_averaged(self):
        posts = hour_posts(10, [10], source="views") + hour_posts(10, [50], source="reach")
        platform = platform_of(run(posts), "youtube")
        assert rates(group_of(platform, "views")) == [pytest.approx(10.0)]
        assert rates(group_of(platform, "reach")) == [pytest.approx(50.0)]
        assert all(r.sample_count == 1 for r in recs(platform))

    def test_different_sources_do_not_pool_to_meet_minimum_sample_size(self):
        posts = hour_posts(10, [10, 10], source="views") + hour_posts(10, [10], source="reach")
        result = run(posts, min_sample_size=3)
        platform = platform_of(result, "youtube")
        assert platform.status == "insufficient_data"
        assert platform.reason == "no_qualifying_hours"
        assert platform.analyzed_post_count == 3
        assert result.status == "insufficient_data"
        for group in platform.comparison_groups:
            assert group.status == "insufficient_data"
            assert group.reason == "no_qualifying_hours"
            assert group.recommendations == ()

    def test_other_source_cannot_influence_a_ranking(self):
        base = []
        for hour, rate in {8: 10, 9: 20, 10: 30, 11: 40}.items():
            base += hour_posts(hour, [rate], source="views")
        noise = (
            hour_posts(8, [99], source="reach")
            + hour_posts(9, [1, 1], source="reach")
            + hour_posts(12, [99], source="impressions")
        )
        without = platform_of(run(base), "youtube")
        with_noise = platform_of(run(base + noise), "youtube")

        assert group_of(with_noise, "views") == group_of(without, "views")
        assert hours(group_of(with_noise, "views")) == [11, 10, 9]
        assert 12 not in hours(group_of(with_noise, "views"))
        assert hours(group_of(with_noise, "reach")) == [8, 9]
        assert hours(group_of(with_noise, "impressions")) == [12]

    def test_each_source_group_has_its_own_top_three(self):
        posts = []
        for hour, rate in {1: 10, 2: 20, 3: 30, 4: 40}.items():
            posts += hour_posts(hour, [rate], source="views")
            posts += hour_posts(hour, [rate + 1], source="reach")
        platform = platform_of(run(posts), "youtube")
        assert hours(group_of(platform, "views")) == [4, 3, 2]
        assert hours(group_of(platform, "reach")) == [4, 3, 2]
        assert len(recs(platform)) == 6

    def test_groups_are_independent_across_platforms_and_sources(self):
        posts = (
            hour_posts(5, [10], platform="youtube", source="views")
            + hour_posts(5, [20], platform="instagram", source="views")
            + hour_posts(5, [30], platform="instagram", source="reach")
        )
        result = run(posts)
        youtube = platform_of(result, "youtube")
        instagram = platform_of(result, "instagram")
        assert [g.denominator_source for g in youtube.comparison_groups] == ["views"]
        assert [g.denominator_source for g in instagram.comparison_groups] == ["reach", "views"]
        assert rates(group_of(youtube, "views")) == [pytest.approx(10.0)]
        assert rates(group_of(instagram, "views")) == [pytest.approx(20.0)]
        assert rates(group_of(instagram, "reach")) == [pytest.approx(30.0)]

    def test_groups_are_listed_in_precedence_order_regardless_of_input_order(self):
        posts = (
            hour_posts(1, [10], source="views")
            + hour_posts(2, [10], source="impressions")
            + hour_posts(3, [10], source="reach")
        )
        for ordered in (posts, list(reversed(posts))):
            platform = platform_of(run(ordered), "youtube")
            assert [g.denominator_source for g in platform.comparison_groups] == [
                "reach",
                "impressions",
                "views",
            ]

    def test_group_counts_add_up_to_platform_count(self):
        posts = hour_posts(1, [10, 10], source="views") + hour_posts(2, [10], source="reach")
        platform = platform_of(run(posts), "youtube")
        assert group_of(platform, "views").analyzed_post_count == 2
        assert group_of(platform, "reach").analyzed_post_count == 1
        assert platform.analyzed_post_count == 3

    def test_every_recommendation_carries_its_group_source_and_platform(self):
        posts = hour_posts(1, [10], source="views") + hour_posts(2, [10], source="reach")
        platform = platform_of(run(posts), "youtube")
        for group in platform.comparison_groups:
            assert all(
                r.denominator_source == group.denominator_source for r in group.recommendations
            )
            assert all(r.platform == "youtube" for r in group.recommendations)


# --------------------------------------------------------------------------
# Overflow and non-finite guards
# --------------------------------------------------------------------------

NON_FINITE_METRICS = [
    pytest.param({"views": 100, "likes": 1e308, "comments": 1e308}, id="summation-overflow"),
    pytest.param({"views": 1e-300, "likes": 1e308}, id="division-overflow"),
    pytest.param({"views": 1, "likes": 2e306}, id="scaling-overflow"),
]


class TestNonFiniteGuards:
    @pytest.mark.parametrize("metrics", NON_FINITE_METRICS)
    def test_non_finite_rate_returns_none_but_denominator_exists(self, metrics):
        parsed = parse_metric_snapshot(snap(**metrics))
        assert parsed is not None
        assert select_denominator(parsed) is not None
        assert calculate_engagement_result(parsed) is None
        assert calculate_engagement_rate(parsed) is None

    @pytest.mark.parametrize("metrics", NON_FINITE_METRICS)
    def test_non_finite_posts_never_enter_recommendations(self, metrics):
        result = run([make_post(snapshots=[snap(**metrics)])])
        platform = platform_of(result, "youtube")
        assert platform.status == "insufficient_data"
        assert platform.reason == "no_finite_engagement_rate"
        assert platform.eligible_post_count == 1
        assert platform.analyzed_post_count == 0
        assert platform.comparison_groups == ()
        assert result.status == "insufficient_data"
        assert result.reason == "no_platform_has_sufficient_data"

    def test_non_finite_post_is_excluded_but_others_still_count(self):
        posts = hour_posts(10, [10, 20]) + [
            make_post(
                "boom",
                published_at="2024-01-01T10:30:00Z",
                snapshots=[snap(views=100, likes=1e308, comments=1e308)],
            )
        ]
        platform = platform_of(run(posts), "youtube")
        [rec] = recs(platform)
        assert rec.sample_count == 2
        assert rec.average_engagement_rate == pytest.approx(15.0)
        assert platform.eligible_post_count == 3
        assert platform.analyzed_post_count == 2

    def test_non_finite_result_does_not_fall_back_to_lower_precedence_denominator(self):
        # Positive reach selects the reach source; its rate overflows, so the
        # post is excluded rather than re-rated against impressions/views.
        s = snap(reach=1e-300, impressions=100, views=100, likes=1e10)
        platform = platform_of(run([make_post(snapshots=[s])]), "youtube")
        assert platform.comparison_groups == ()
        assert platform.reason == "no_finite_engagement_rate"

    def test_no_denominator_reason_wins_when_nothing_overflowed(self):
        platform = platform_of(run([make_post(snapshots=[snap(views=0, likes=5)])]), "youtube")
        assert platform.reason == "no_usable_denominator"

    def test_directly_built_non_finite_snapshot_returns_none(self):
        base = {
            "recorded_at": datetime(2024, 1, 2, tzinfo=UTC),
            "views": 100.0,
            "comments": 0.0,
            "shares": 0.0,
            "reach": None,
            "impressions": None,
        }
        assert calculate_engagement_result(MetricSnapshot(likes=float("inf"), **base)) is None
        assert calculate_engagement_result(MetricSnapshot(likes=float("nan"), **base)) is None

    def test_directly_built_non_finite_denominator_is_not_usable(self):
        snapshot = MetricSnapshot(
            recorded_at=datetime(2024, 1, 2, tzinfo=UTC),
            views=100.0,
            likes=10.0,
            comments=0.0,
            shares=0.0,
            reach=float("inf"),
            impressions=None,
        )
        assert select_denominator(snapshot) == ("views", 100.0)

    def test_average_that_would_overflow_stays_finite(self):
        # Each rate is 1.5e308; their plain sum is infinite.
        platform = platform_of(run(hour_posts(10, [1.5e308, 1.5e308])), "youtube")
        [rec] = recs(platform)
        assert rec.sample_count == 2
        assert math.isfinite(rec.average_engagement_rate)
        assert rec.average_engagement_rate == pytest.approx(1.5e308)

    def test_output_never_contains_non_finite_numbers(self):
        posts = hour_posts(10, [1.5e308, 1.5e308]) + [
            make_post("boom", snapshots=[snap(views=1, likes=2e306)])
        ]
        data = run(posts).to_dict()
        json.dumps(data, allow_nan=False)

    def test_safe_mean_of_normal_values(self):
        assert safe_mean([1.0, 2.0, 3.0]) == pytest.approx(2.0)

    def test_safe_mean_of_empty_input_is_none(self):
        assert safe_mean([]) is None

    def test_safe_mean_avoids_overflow_when_true_mean_is_finite(self):
        assert safe_mean([1.5e308, 1.5e308]) == pytest.approx(1.5e308)

    @pytest.mark.parametrize(
        "values",
        [[float("inf")], [float("nan")], [float("inf"), float("-inf")], [1.0, float("inf")]],
    )
    def test_safe_mean_rejects_non_finite_inputs(self, values):
        assert safe_mean(values) is None


# --------------------------------------------------------------------------
# Directly constructed MetricSnapshot instances
# --------------------------------------------------------------------------


def direct_snapshot(**overrides):
    """Valid MetricSnapshot built directly (10% against reach by default)."""
    values = {
        "recorded_at": datetime(2024, 1, 2, tzinfo=UTC),
        "views": 100.0,
        "likes": 10.0,
        "comments": 5.0,
        "shares": 5.0,
        "reach": 200.0,
        "impressions": 400.0,
    }
    values.update(overrides)
    return MetricSnapshot(**values)


NEGATIVE_VALUES = [-1.0, -0.5, -1e-9, -1, float("-inf")]
NON_FINITE_VALUES = [float("nan"), float("inf"), float("-inf")]


class TestDirectSnapshotValidation:
    def test_valid_direct_snapshot_is_accepted(self):
        snapshot = direct_snapshot()
        assert is_valid_metric_snapshot(snapshot) is True
        result = calculate_engagement_result(snapshot)
        assert isinstance(result, EngagementRate)
        assert result.denominator_source == "reach"
        assert result.rate == pytest.approx(10.0)
        assert calculate_engagement_rate(snapshot) == pytest.approx(10.0)

    def test_valid_direct_snapshot_with_only_views(self):
        snapshot = direct_snapshot(reach=None, impressions=None)
        assert is_valid_metric_snapshot(snapshot) is True
        result = calculate_engagement_result(snapshot)
        assert result.denominator_source == "views"
        assert result.rate == pytest.approx(20.0)

    def test_valid_direct_snapshot_with_no_optional_metrics(self):
        snapshot = direct_snapshot(views=None, reach=None, impressions=None)
        assert is_valid_metric_snapshot(snapshot) is True
        assert calculate_engagement_result(snapshot) is None  # no denominator

    def test_valid_direct_snapshot_with_zero_and_int_values(self):
        snapshot = direct_snapshot(views=0, likes=3, comments=0, shares=0, reach=0, impressions=50)
        assert is_valid_metric_snapshot(snapshot) is True
        result = calculate_engagement_result(snapshot)
        assert result.denominator_source == "impressions"
        assert result.rate == pytest.approx(6.0)

    def test_denominator_precedence_is_unchanged_for_valid_direct_snapshots(self):
        assert calculate_engagement_result(direct_snapshot()).denominator_source == "reach"
        assert (
            calculate_engagement_result(direct_snapshot(reach=0.0)).denominator_source
            == "impressions"
        )
        assert (
            calculate_engagement_result(
                direct_snapshot(reach=0.0, impressions=None)
            ).denominator_source
            == "views"
        )

    def test_direct_snapshot_matches_parsed_snapshot(self):
        parsed = parse_metric_snapshot(
            snap(views=100, likes=10, comments=5, shares=5, reach=200, impressions=400)
        )
        direct = direct_snapshot()
        assert parsed == direct
        assert calculate_engagement_result(parsed) == calculate_engagement_result(direct)

    # Missing interaction counts cannot be treated as measured zero.

    def test_none_engagement_metrics_are_accepted_but_do_not_create_a_rate(self):
        snapshot = direct_snapshot(likes=None, comments=None, shares=None)
        assert is_valid_metric_snapshot(snapshot) is True
        assert calculate_engagement_result(snapshot) is None

    @pytest.mark.parametrize("field_name", ["likes", "comments", "shares"])
    def test_single_none_engagement_metric_prevents_rate(self, field_name):
        snapshot = direct_snapshot(**{field_name: None})
        assert is_valid_metric_snapshot(snapshot) is True
        assert calculate_engagement_rate(snapshot) is None

    @pytest.mark.parametrize("field_name", ["likes", "comments", "shares"])
    def test_none_engagement_metric_differs_from_explicit_zero(self, field_name):
        assert calculate_engagement_result(direct_snapshot(**{field_name: None})) is None
        assert calculate_engagement_result(direct_snapshot(**{field_name: 0.0})) is not None

    # Negative engagement metrics

    @pytest.mark.parametrize("field_name", ["likes", "comments", "shares"])
    @pytest.mark.parametrize("bad_value", NEGATIVE_VALUES)
    def test_negative_engagement_metric_is_rejected(self, field_name, bad_value):
        snapshot = direct_snapshot(**{field_name: bad_value})
        assert is_valid_metric_snapshot(snapshot) is False
        assert calculate_engagement_result(snapshot) is None
        assert calculate_engagement_rate(snapshot) is None

    def test_negative_engagement_metric_cannot_be_offset_by_positive_ones(self):
        # 50 + (-40) + 0 would otherwise look like a valid 10% rate.
        snapshot = direct_snapshot(likes=50.0, comments=-40.0, shares=0.0)
        assert calculate_engagement_result(snapshot) is None

    # Negative denominators

    @pytest.mark.parametrize("field_name", ["views", "reach", "impressions"])
    @pytest.mark.parametrize("bad_value", NEGATIVE_VALUES)
    def test_negative_denominator_is_rejected(self, field_name, bad_value):
        snapshot = direct_snapshot(**{field_name: bad_value})
        assert is_valid_metric_snapshot(snapshot) is False
        assert calculate_engagement_result(snapshot) is None
        assert calculate_engagement_rate(snapshot) is None

    def test_negative_reach_does_not_fall_back_to_impressions_or_views(self):
        snapshot = direct_snapshot(reach=-5.0)
        assert select_denominator(snapshot) == ("impressions", 400.0)
        assert calculate_engagement_result(snapshot) is None

    def test_negative_impressions_does_not_fall_back_to_views(self):
        snapshot = direct_snapshot(reach=None, impressions=-5.0)
        assert select_denominator(snapshot) == ("views", 100.0)
        assert calculate_engagement_result(snapshot) is None

    def test_negative_lower_precedence_denominator_still_rejects_snapshot(self):
        snapshot = direct_snapshot(views=-1.0)
        assert select_denominator(snapshot) == ("reach", 200.0)
        assert calculate_engagement_result(snapshot) is None

    # NaN / infinity in engagement metrics

    @pytest.mark.parametrize("field_name", ["likes", "comments", "shares"])
    @pytest.mark.parametrize("bad_value", NON_FINITE_VALUES)
    def test_non_finite_engagement_metric_is_rejected(self, field_name, bad_value):
        snapshot = direct_snapshot(**{field_name: bad_value})
        assert is_valid_metric_snapshot(snapshot) is False
        assert calculate_engagement_result(snapshot) is None
        assert calculate_engagement_rate(snapshot) is None

    # Non-finite denominators

    @pytest.mark.parametrize("field_name", ["views", "reach", "impressions"])
    @pytest.mark.parametrize("bad_value", NON_FINITE_VALUES)
    def test_non_finite_denominator_is_rejected(self, field_name, bad_value):
        snapshot = direct_snapshot(**{field_name: bad_value})
        assert is_valid_metric_snapshot(snapshot) is False
        assert calculate_engagement_result(snapshot) is None
        assert calculate_engagement_rate(snapshot) is None

    def test_non_finite_reach_does_not_fall_back_to_lower_precedence_denominator(self):
        snapshot = direct_snapshot(reach=float("inf"))
        assert select_denominator(snapshot) == ("impressions", 400.0)
        assert calculate_engagement_result(snapshot) is None

    def test_nan_reach_does_not_fall_back_to_views(self):
        snapshot = direct_snapshot(reach=float("nan"), impressions=None)
        assert select_denominator(snapshot) == ("views", 100.0)
        assert calculate_engagement_result(snapshot) is None

    # Other invalid shapes

    @pytest.mark.parametrize("field_name", METRIC_FIELDS)
    @pytest.mark.parametrize("bad_value", [True, False, "5", [], {}, 10**400])
    def test_non_numeric_or_unconvertible_metric_is_rejected(self, field_name, bad_value):
        snapshot = direct_snapshot(**{field_name: bad_value})
        assert is_valid_metric_snapshot(snapshot) is False
        assert calculate_engagement_result(snapshot) is None

    @pytest.mark.parametrize("raw", [None, "text", 5, [], {}, snap(views=100, likes=10)])
    def test_non_snapshot_objects_are_invalid(self, raw):
        assert is_valid_metric_snapshot(raw) is False
        assert calculate_engagement_result(raw) is None

    # select_denominator stays a standalone selector

    def test_select_denominator_behavior_is_unchanged_for_invalid_snapshots(self):
        assert select_denominator(direct_snapshot(likes=-1.0)) == ("reach", 200.0)
        assert select_denominator(direct_snapshot(reach=-1.0, impressions=0.0)) == (
            "views",
            100.0,
        )
        assert select_denominator(direct_snapshot(reach=None, impressions=None, views=-1.0)) is None

    def test_select_denominator_skips_huge_ints_without_raising(self):
        huge = 10**400
        assert select_denominator(direct_snapshot(reach=huge)) == ("impressions", 400.0)
        assert select_denominator(direct_snapshot(reach=huge, impressions=-huge)) == (
            "views",
            100.0,
        )
        assert select_denominator(direct_snapshot(reach=huge, impressions=huge, views=huge)) is None

    def test_huge_int_denominator_still_rejects_snapshot_as_a_whole(self):
        assert calculate_engagement_result(direct_snapshot(reach=10**400)) is None
        assert calculate_engagement_result(direct_snapshot(views=10**400)) is None

    def test_invalid_direct_snapshot_is_not_rateable_end_to_end(self):
        # The parser and the direct-snapshot guard agree on what is invalid.
        for field_name in METRIC_FIELDS:
            for bad_value in (-1.0, float("nan"), float("inf")):
                metrics = {"views": 100, "likes": 10}
                metrics[field_name] = bad_value
                assert parse_metric_snapshot(snap(**metrics)) is None
                assert (
                    calculate_engagement_result(direct_snapshot(**{field_name: bad_value})) is None
                )


# --------------------------------------------------------------------------
# Calculations
# --------------------------------------------------------------------------


class TestCalculations:
    def test_average_of_per_post_rates(self):
        assert single_rate(hour_posts(10, [10, 20])) == pytest.approx(15.0)

    def test_average_is_per_post_not_pooled(self):
        # Pooled: (10+90)/(100+1000)*100 ~ 9.09; per-post average: (10+9)/2 = 9.5
        posts = [
            make_post("a", snapshots=[snap(views=100, likes=10)]),
            make_post("b", snapshots=[snap(views=1000, likes=90)]),
        ]
        assert single_rate(posts) == pytest.approx(9.5)

    def test_percentages_round_to_two_decimals(self):
        post = make_post(snapshots=[snap(views=3, likes=1)])
        assert single_rate([post]) == 33.33

    def test_average_rounds_after_averaging(self):
        assert single_rate(hour_posts(10, [10, 10, 10.01]), min_sample_size=1) == 10.0

    def test_sample_count_is_number_of_rated_posts_in_hour(self):
        result = run(hour_posts(10, [10, 20, 30]))
        [rec] = recs(platform_of(result, "youtube"))
        assert rec.sample_count == 3
        assert rec.average_engagement_rate == pytest.approx(20.0)
        assert rec.rank == 1
        assert rec.hour == 10
        assert rec.platform == "youtube"
        assert rec.denominator_source == "views"

    def test_hours_are_grouped_across_days(self):
        posts = hour_posts(9, [10], day="2024-01-01") + hour_posts(9, [30], day="2024-01-02")
        [rec] = recs(platform_of(run(posts), "youtube"))
        assert rec.sample_count == 2
        assert rec.average_engagement_rate == pytest.approx(20.0)


# --------------------------------------------------------------------------
# Platform separation
# --------------------------------------------------------------------------


class TestPlatformSeparation:
    def test_platforms_are_never_mixed(self):
        posts = (
            hour_posts(10, [10, 10, 10], platform="youtube")
            + hour_posts(12, [5, 5, 5], platform="youtube")
            + hour_posts(10, [50, 50, 50], platform="instagram")
        )
        result = run(posts, min_sample_size=3)
        youtube = platform_of(result, "youtube")
        instagram = platform_of(result, "instagram")
        assert hours(youtube) == [10, 12]
        assert rates(youtube) == [pytest.approx(10.0), pytest.approx(5.0)]
        assert hours(instagram) == [10]
        assert rates(instagram) == [pytest.approx(50.0)]
        assert recs(youtube)[0].sample_count == 3
        assert recs(instagram)[0].sample_count == 3

    def test_platforms_are_sorted_alphabetically(self):
        posts = hour_posts(10, [10], platform="youtube") + hour_posts(
            10, [10], platform="instagram"
        )
        assert [p.platform for p in run(posts).platforms] == ["instagram", "youtube"]

    def test_samples_from_different_platforms_do_not_combine_to_qualify(self):
        posts = hour_posts(8, [10, 10], platform="youtube") + hour_posts(
            8, [10], platform="instagram"
        )
        result = run(posts, min_sample_size=3)
        assert result.status == "insufficient_data"
        assert result.reason == "no_platform_has_sufficient_data"
        for platform in result.platforms:
            assert platform.status == "insufficient_data"
            assert platform.reason == "no_qualifying_hours"
            assert recs(platform) == []

    def test_one_sufficient_platform_makes_overall_status_ok(self):
        posts = hour_posts(10, [10, 10, 10], platform="youtube") + hour_posts(
            10, [10], platform="instagram"
        )
        result = run(posts, min_sample_size=3)
        assert result.status == "ok"
        assert result.reason is None
        assert platform_of(result, "youtube").status == "ok"
        assert platform_of(result, "instagram").status == "insufficient_data"


# --------------------------------------------------------------------------
# Ranking and ties
# --------------------------------------------------------------------------


class TestRanking:
    def test_top_three_hours_are_ranked_by_average_rate(self):
        posts = []
        for hour, rate in {9: 30, 10: 10, 11: 20, 12: 40, 13: 5}.items():
            posts += hour_posts(hour, [rate])
        platform = platform_of(run(posts), "youtube")
        assert hours(platform) == [12, 9, 11]
        assert [r.rank for r in recs(platform)] == [1, 2, 3]
        assert rates(platform) == [pytest.approx(40.0), pytest.approx(30.0), pytest.approx(20.0)]

    def test_fewer_than_three_qualifying_hours_returns_fewer(self):
        posts = hour_posts(9, [30]) + hour_posts(10, [20])
        assert hours(platform_of(run(posts), "youtube")) == [9, 10]

    def test_ties_are_broken_by_hour_ascending(self):
        posts = []
        for hour, rate in {22: 10, 14: 10, 6: 10, 3: 50}.items():
            posts += hour_posts(hour, [rate])
        assert hours(platform_of(run(posts), "youtube")) == [3, 6, 14]

    def test_ties_are_decided_on_displayed_rounded_values(self):
        # Both hours average 0.15 once rounded; floating-point noise must not decide order.
        posts = hour_posts(5, [0.1, 0.2]) + hour_posts(4, [0.15, 0.15])
        platform = platform_of(run(posts), "youtube")
        assert hours(platform) == [4, 5]
        assert rates(platform) == [0.15, 0.15]

    def test_ranking_is_independent_of_input_order(self):
        posts = []
        for hour, rate in {9: 30, 10: 10, 11: 20, 12: 40, 3: 40}.items():
            posts += hour_posts(hour, [rate])
        forward = run(posts)
        backward = run(list(reversed(posts)))
        assert forward == backward
        assert hours(platform_of(forward, "youtube")) == [3, 12, 9]

    def test_zero_engagement_hours_can_still_be_ranked(self):
        platform = platform_of(run(hour_posts(7, [0, 0])), "youtube")
        assert hours(platform) == [7]
        assert rates(platform) == [0.0]


# --------------------------------------------------------------------------
# Minimum sample size
# --------------------------------------------------------------------------


class TestMinimumSampleSize:
    def test_default_minimum_is_three(self):
        result = analyze_posting_times(hour_posts(10, [10, 10, 10]))
        assert result.minimum_sample_size == 3
        platform = platform_of(result, "youtube")
        assert platform.minimum_sample_size == 3
        assert group_of(platform).minimum_sample_size == 3

    def test_hours_below_default_minimum_do_not_qualify(self):
        posts = hour_posts(9, [90, 90]) + hour_posts(10, [10, 10, 10])
        platform = platform_of(analyze_posting_times(posts), "youtube")
        assert hours(platform) == [10]

    def test_exactly_minimum_qualifies(self):
        platform = platform_of(analyze_posting_times(hour_posts(9, [10, 10, 10])), "youtube")
        assert hours(platform) == [9]

    def test_minimum_is_configurable(self):
        posts = hour_posts(9, [90, 90]) + hour_posts(10, [10, 10, 10])
        platform = platform_of(analyze_posting_times(posts, min_sample_size=2), "youtube")
        assert hours(platform) == [9, 10]
        assert platform.minimum_sample_size == 2

    def test_single_high_rate_post_does_not_beat_larger_sample(self):
        posts = hour_posts(5, [90]) + hour_posts(6, [10, 10, 10])
        platform = platform_of(analyze_posting_times(posts), "youtube")
        assert hours(platform) == [6]

    @pytest.mark.parametrize("bad_value", [0, -1])
    def test_non_positive_minimum_raises_value_error(self, bad_value):
        with pytest.raises(ValueError, match="min_sample_size"):
            analyze_posting_times([make_post()], min_sample_size=bad_value)

    @pytest.mark.parametrize("bad_value", [True, False, 2.5, "3", None, []])
    def test_non_integer_minimum_raises_type_error(self, bad_value):
        with pytest.raises(TypeError, match="min_sample_size"):
            analyze_posting_times([make_post()], min_sample_size=bad_value)


# --------------------------------------------------------------------------
# Insufficient data and empty/malformed inputs
# --------------------------------------------------------------------------


class TestInsufficientData:
    @pytest.mark.parametrize("posts", [[], None, ()])
    def test_empty_input_reports_no_posts(self, posts):
        result = analyze_posting_times(posts)
        assert result.status == "insufficient_data"
        assert result.reason == "no_posts"
        assert result.platforms == ()
        assert result.minimum_sample_size == 3

    def test_no_published_posts(self):
        result = run([make_post(status="draft")])
        assert result.status == "insufficient_data"
        assert result.reason == "no_eligible_posts"
        assert result.platforms == ()

    def test_posts_without_snapshots(self):
        result = run([make_post(snapshots=[])])
        platform = platform_of(result, "youtube")
        assert result.status == "insufficient_data"
        assert result.reason == "no_platform_has_sufficient_data"
        assert platform.reason == "no_valid_metric_snapshots"
        assert platform.comparison_groups == ()

    def test_posts_with_only_invalid_snapshots(self):
        result = run([make_post(snapshots=[snap(views=100, likes=-1)])])
        assert platform_of(result, "youtube").reason == "no_valid_metric_snapshots"

    def test_posts_without_usable_denominators(self):
        result = run([make_post(snapshots=[snap(views=0, likes=5)])])
        assert platform_of(result, "youtube").reason == "no_usable_denominator"
        assert result.status == "insufficient_data"

    def test_no_qualifying_buckets(self):
        result = analyze_posting_times(hour_posts(9, [10, 10]) + hour_posts(10, [10, 10]))
        platform = platform_of(result, "youtube")
        assert platform.reason == "no_qualifying_hours"
        assert platform.eligible_post_count == 4
        assert platform.analyzed_post_count == 4
        assert recs(platform) == []
        assert group_of(platform).status == "insufficient_data"
        assert group_of(platform).reason == "no_qualifying_hours"
        assert result.status == "insufficient_data"

    def test_partial_data_counts_are_reported(self):
        posts = [make_post("a"), make_post("b", snapshots=[])]
        platform = platform_of(run(posts), "youtube")
        assert platform.status == "ok"
        assert platform.eligible_post_count == 2
        assert platform.analyzed_post_count == 1

    def test_insufficient_platform_never_invents_recommendations(self):
        result = run([make_post(snapshots=[snap(views=0, likes=5)])])
        assert all(recs(p) == [] for p in result.platforms)

    def test_one_group_can_be_ok_while_another_is_insufficient(self):
        posts = hour_posts(10, [10, 10, 10], source="views") + hour_posts(10, [10], source="reach")
        platform = platform_of(run(posts, min_sample_size=3), "youtube")
        assert platform.status == "ok"
        assert group_of(platform, "views").status == "ok"
        assert group_of(platform, "reach").status == "insufficient_data"
        assert group_of(platform, "reach").recommendations == ()


# --------------------------------------------------------------------------
# Serialization and structure
# --------------------------------------------------------------------------


class TestSerialization:
    def test_ok_result_to_dict(self):
        result = run([make_post()])
        assert result.to_dict() == {
            "status": "ok",
            "reason": None,
            "minimum_sample_size": 1,
            "platforms": [
                {
                    "platform": "youtube",
                    "status": "ok",
                    "reason": None,
                    "minimum_sample_size": 1,
                    "eligible_post_count": 1,
                    "analyzed_post_count": 1,
                    "comparison_groups": [
                        {
                            "platform": "youtube",
                            "denominator_source": "views",
                            "status": "ok",
                            "reason": None,
                            "minimum_sample_size": 1,
                            "analyzed_post_count": 1,
                            "recommendations": [
                                {
                                    "platform": "youtube",
                                    "denominator_source": "views",
                                    "rank": 1,
                                    "hour": 10,
                                    "sample_count": 1,
                                    "average_engagement_rate": 10.0,
                                }
                            ],
                        }
                    ],
                }
            ],
        }

    def test_insufficient_result_to_dict(self):
        assert analyze_posting_times([]).to_dict() == {
            "status": "insufficient_data",
            "reason": "no_posts",
            "minimum_sample_size": 3,
            "platforms": [],
        }

    def test_platform_level_insufficient_to_dict(self):
        data = run([make_post(snapshots=[])]).to_dict()
        assert data["platforms"][0]["status"] == "insufficient_data"
        assert data["platforms"][0]["reason"] == "no_valid_metric_snapshots"
        assert data["platforms"][0]["comparison_groups"] == []

    def test_group_level_insufficient_to_dict(self):
        data = run(hour_posts(9, [10]), min_sample_size=2).to_dict()
        [group] = data["platforms"][0]["comparison_groups"]
        assert group == {
            "platform": "youtube",
            "denominator_source": "views",
            "status": "insufficient_data",
            "reason": "no_qualifying_hours",
            "minimum_sample_size": 2,
            "analyzed_post_count": 1,
            "recommendations": [],
        }

    def test_to_dict_exposes_denominator_source_for_every_group(self):
        posts = hour_posts(10, [10], source="views") + hour_posts(
            4, [30], platform="instagram", source="reach"
        )
        data = run(posts).to_dict()
        sources = {
            (p["platform"], g["denominator_source"])
            for p in data["platforms"]
            for g in p["comparison_groups"]
        }
        assert sources == {("youtube", "views"), ("instagram", "reach")}
        for platform in data["platforms"]:
            for group in platform["comparison_groups"]:
                assert all(
                    r["denominator_source"] == group["denominator_source"]
                    for r in group["recommendations"]
                )

    def test_to_dict_is_json_serializable(self):
        posts = hour_posts(10, [10, 20], platform="youtube") + hour_posts(
            4, [30], platform="instagram", source="reach"
        )
        data = run(posts).to_dict()
        assert json.loads(json.dumps(data, allow_nan=False)) == data
        assert isinstance(data["platforms"], list)
        assert isinstance(data["platforms"][0]["comparison_groups"], list)
        assert isinstance(data["platforms"][0]["comparison_groups"][0]["recommendations"], list)

    def test_results_are_frozen(self):
        result = run([make_post()])
        group = result.platforms[0].comparison_groups[0]
        with pytest.raises(FrozenInstanceError):
            result.status = "other"
        with pytest.raises(FrozenInstanceError):
            result.platforms[0].reason = "x"
        with pytest.raises(FrozenInstanceError):
            group.denominator_source = "reach"
        with pytest.raises(FrozenInstanceError):
            group.recommendations[0].hour = 1

    def test_result_types(self):
        result = run([make_post()])
        assert isinstance(result, PostingTimeAnalysis)
        assert isinstance(result.platforms[0], PlatformPostingTime)
        assert isinstance(result.platforms[0].comparison_groups[0], ComparisonGroup)
        assert isinstance(
            result.platforms[0].comparison_groups[0].recommendations[0], HourRecommendation
        )

    def test_field_names(self):
        assert [f.name for f in fields(PostingTimeAnalysis)] == [
            "status",
            "reason",
            "minimum_sample_size",
            "platforms",
        ]
        assert [f.name for f in fields(PlatformPostingTime)] == [
            "platform",
            "status",
            "reason",
            "minimum_sample_size",
            "eligible_post_count",
            "analyzed_post_count",
            "comparison_groups",
        ]
        assert [f.name for f in fields(ComparisonGroup)] == [
            "platform",
            "denominator_source",
            "status",
            "reason",
            "minimum_sample_size",
            "analyzed_post_count",
            "recommendations",
        ]
        assert [f.name for f in fields(HourRecommendation)] == [
            "platform",
            "denominator_source",
            "rank",
            "hour",
            "sample_count",
            "average_engagement_rate",
        ]
        assert [f.name for f in fields(EngagementRate)] == ["rate", "denominator_source"]


def test_metric_availability_preserves_zero_and_excludes_unavailable_and_unknown():
    measured = parse_metric_snapshot({
        "recorded_at": "2024-01-02T00:00:00Z",
        "views": 0,
        "likes": 0,
        "metric_snapshot": {
            "status": "success",
            "values": {"views": 0, "likes": 0},
            "availability": {"views": "available", "likes": "available"},
        },
    })
    unavailable = parse_metric_snapshot({
        "recorded_at": "2024-01-02T00:00:00Z",
        "views": 0,
        "likes": 0,
        "metric_snapshot": {
            "status": "success",
            "values": {"views": None, "likes": None},
            "availability": {"views": "unavailable", "likes": "unavailable"},
        },
    })
    failed = parse_metric_snapshot({
        "recorded_at": "2024-01-02T00:00:00Z",
        "views": 0,
        "likes": 0,
        "metric_snapshot": {"status": "provider_error", "values": {}, "availability": {}},
    })
    historical = parse_metric_snapshot({"recorded_at": "2024-01-02T00:00:00Z", "views": 0, "likes": 0})

    assert measured and (measured.views, measured.likes) == (0.0, 0.0)
    assert measured.availability["views"] == "available"
    assert unavailable and unavailable.views is None and unavailable.likes is None
    assert unavailable.availability["views"] == "unavailable"
    assert failed and failed.status == "provider_error" and failed.views is None
    assert historical and historical.status == "unknown" and historical.views is None
    assert historical.availability["views"] == "unknown"
    assert calculate_engagement_result(unavailable) is None
    assert calculate_engagement_result(historical) is None


def test_legacy_nonzero_and_malformed_status_are_not_measurements():
    from app.analytics.posting_time_analysis import select_latest_snapshot

    time = "2026-01-01T00:00:00Z"
    historical = parse_metric_snapshot({"recorded_at": time, "views": 100, "likes": 9})
    malformed = parse_metric_snapshot({
        "recorded_at": time, "views": 100,
        "metric_snapshot": {"status": [], "values": {"views": 100},
                            "availability": {"views": "available"}},
    })
    assert historical.status == malformed.status == "unknown"
    assert historical.views is malformed.views is None
    assert historical.likes is None
    measured = {
        "recorded_at": time,
        "metric_snapshot": {"status": "success", "values": {"views": 10, "likes": 0},
                            "availability": {"views": "available", "likes": "available"}},
    }
    partial = {
        "recorded_at": time,
        "metric_snapshot": {"status": "success", "values": {"views": 10},
                            "availability": {"views": "available"}},
    }
    assert select_latest_snapshot([partial, measured]).likes == 0
