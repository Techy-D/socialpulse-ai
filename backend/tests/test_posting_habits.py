"""Unit tests for the pure posting-habit calculation service."""

from __future__ import annotations

import json
import uuid
from dataclasses import FrozenInstanceError, fields
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest

from app.analytics.posting_habits import (
    ContentTypeShare,
    PostingConsistency,
    PostingFrequency,
    PostingGaps,
    PostingHabits,
    WeeklyTrendPoint,
    calculate_consistency,
    calculate_content_type_mix,
    calculate_frequency,
    calculate_posting_gaps,
    calculate_posting_habits,
    calculate_weekly_trend,
    count_period_days,
    extract_valid_posts,
    normalize_post_type,
    parse_timestamp,
    resolve_period,
)

KOLKATA = ZoneInfo("Asia/Kolkata")
MISSING = object()  # sentinel: omit a key from a generated row


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


class _NoOffsetTZ(tzinfo):
    """A tzinfo that exists but cannot report a UTC offset."""

    def utcoffset(self, dt):
        return None

    def dst(self, dt):
        return None

    def tzname(self, dt):
        return None


def make_post(
    post_id="p1",
    published_at="2024-01-01T10:00:00Z",
    post_type="image",
    status="published",
    **extra,
):
    """Build a post row. Pass MISSING for any argument to omit that key."""
    row = {
        "id": post_id,
        "published_at": published_at,
        "post_type": post_type,
        "status": status,
    }
    row = {key: value for key, value in row.items() if value is not MISSING}
    row.update(extra)
    return row


def make_posts(timestamps, post_type="image"):
    """Build published posts with unique ids at the given timestamps."""
    return [
        make_post(post_id=f"p{index}", published_at=ts, post_type=post_type)
        for index, ts in enumerate(timestamps)
    ]


def valid(posts, tz=UTC):
    return extract_valid_posts(posts, tz)


def hours_after(base, offsets):
    return [base + timedelta(hours=h) for h in offsets]


# --------------------------------------------------------------------------
# parse_timestamp
# --------------------------------------------------------------------------


class TestParseTimestamp:
    @pytest.mark.parametrize(
        "value", [None, "", "   ", "not-a-date", "2024-13-45", 123, 1.5, [], {}]
    )
    def test_missing_or_invalid_returns_none(self, value):
        assert parse_timestamp(value) is None

    def test_naive_string_is_treated_as_utc(self):
        result = parse_timestamp("2024-01-01T10:00:00")
        assert result == datetime(2024, 1, 1, 10, 0, tzinfo=UTC)
        assert result.utcoffset() == timedelta(0)

    def test_naive_datetime_is_treated_as_utc(self):
        result = parse_timestamp(datetime(2024, 1, 1, 10, 0))
        assert result == datetime(2024, 1, 1, 10, 0, tzinfo=UTC)
        assert result.utcoffset() == timedelta(0)

    def test_z_suffix_is_utc(self):
        assert parse_timestamp("2024-01-01T10:00:00Z") == datetime(2024, 1, 1, 10, 0, tzinfo=UTC)

    def test_positive_offset_is_converted_to_utc(self):
        result = parse_timestamp("2024-01-01T10:00:00+05:30")
        assert result == datetime(2024, 1, 1, 4, 30, tzinfo=UTC)
        assert result.utcoffset() == timedelta(0)

    def test_negative_offset_rolls_over_to_next_day(self):
        result = parse_timestamp("2024-01-01T23:30:00-05:00")
        assert result == datetime(2024, 1, 2, 4, 30, tzinfo=UTC)

    def test_aware_datetime_with_zoneinfo_is_converted(self):
        value = datetime(2024, 1, 1, 10, 0, tzinfo=KOLKATA)
        assert parse_timestamp(value) == datetime(2024, 1, 1, 4, 30, tzinfo=UTC)

    def test_tzinfo_without_utcoffset_is_treated_as_utc(self):
        value = datetime(2024, 1, 1, 10, 0, tzinfo=_NoOffsetTZ())
        assert parse_timestamp(value) == datetime(2024, 1, 1, 10, 0, tzinfo=UTC)

    def test_surrounding_whitespace_is_ignored(self):
        assert parse_timestamp("  2024-01-01T10:00:00Z  ") == datetime(
            2024, 1, 1, 10, 0, tzinfo=UTC
        )


# --------------------------------------------------------------------------
# normalize_post_type
# --------------------------------------------------------------------------


class TestNormalizePostType:
    def test_lowercases_and_trims(self):
        assert normalize_post_type("  Video  ") == "video"
        assert normalize_post_type("IMAGE") == "image"

    @pytest.mark.parametrize("value", [None, "", "   ", 5, True, [], {}])
    def test_missing_or_invalid_becomes_unknown(self, value):
        assert normalize_post_type(value) == "unknown"


# --------------------------------------------------------------------------
# extract_valid_posts: filtering
# --------------------------------------------------------------------------


class TestExtractValidPostsFiltering:
    def test_only_published_posts_are_kept_case_insensitively(self):
        posts = [
            make_post("a", status="published"),
            make_post("b", status="Published"),
            make_post("c", status="PUBLISHED"),
            make_post("d", status="  published  "),
            make_post("e", status="draft"),
            make_post("f", status="scheduled"),
            make_post("g", status=None),
            make_post("h", status=MISSING),
            make_post("i", status=123),
        ]
        assert len(valid(posts)) == 4

    @pytest.mark.parametrize("published_at", [MISSING, None, "", "   ", "garbage", 42])
    def test_missing_invalid_or_blank_published_at_is_excluded(self, published_at):
        assert valid([make_post(published_at=published_at)]) == []

    def test_non_mapping_rows_are_skipped(self):
        rows = ["text", None, 5, ["a"], make_post("ok")]
        assert len(valid(rows)) == 1

    def test_empty_and_none_input(self):
        assert valid([]) == []
        assert extract_valid_posts(None) == []

    def test_generator_input_is_supported(self):
        rows = (make_post(f"p{i}", published_at=f"2024-01-0{i + 1}T10:00:00Z") for i in range(3))
        assert len(extract_valid_posts(rows)) == 3

    def test_extra_keys_such_as_metrics_are_ignored(self):
        post = make_post(metrics=[{"views": 10}], social_account_id="acc-1")
        assert len(valid([post])) == 1

    def test_datetime_objects_are_accepted(self):
        post = make_post(published_at=datetime(2024, 1, 1, 10, 0, tzinfo=UTC))
        assert len(valid([post])) == 1

    def test_naive_timestamps_are_utc(self):
        [post] = valid([make_post(published_at="2024-01-01T10:00:00")])
        assert post.published_at == datetime(2024, 1, 1, 10, 0, tzinfo=UTC)
        assert post.local_date == date(2024, 1, 1)

    def test_offset_timestamps_are_converted(self):
        [post] = valid([make_post(published_at="2024-01-01T23:30:00-05:00")])
        assert post.published_at == datetime(2024, 1, 2, 4, 30, tzinfo=UTC)
        assert post.local_date == date(2024, 1, 2)

    @pytest.mark.parametrize("post_type", [None, MISSING, "", "   ", 7])
    def test_missing_or_unknown_post_type_becomes_unknown(self, post_type):
        [post] = valid([make_post(post_type=post_type)])
        assert post.post_type == "unknown"

    def test_post_type_is_normalized(self):
        [post] = valid([make_post(post_type="  Reel ")])
        assert post.post_type == "reel"

    def test_results_are_sorted_by_published_at(self):
        posts = [
            make_post("c", published_at="2024-01-03T10:00:00Z"),
            make_post("a", published_at="2024-01-01T10:00:00Z"),
            make_post("b", published_at="2024-01-02T10:00:00Z"),
        ]
        dates = [p.local_date for p in valid(posts)]
        assert dates == [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]


# --------------------------------------------------------------------------
# extract_valid_posts: deduplication
# --------------------------------------------------------------------------


class TestDeduplication:
    def test_duplicate_valid_ids_count_once(self):
        posts = [make_post("same"), make_post("same"), make_post("same")]
        assert len(valid(posts)) == 1

    def test_joined_metric_snapshot_rows_count_once(self):
        posts = [
            make_post("same", metrics={"views": 1, "recorded_at": "2024-01-01"}),
            make_post("same", metrics={"views": 5, "recorded_at": "2024-01-02"}),
        ]
        assert len(valid(posts)) == 1

    def test_different_ids_are_not_merged(self):
        assert len(valid([make_post("a"), make_post("b")])) == 2

    def test_unpublished_duplicate_does_not_suppress_valid_row(self):
        posts = [make_post("same", status="draft"), make_post("same")]
        assert len(valid(posts)) == 1
        assert len(valid(list(reversed(posts)))) == 1

    def test_invalid_timestamp_duplicate_does_not_suppress_valid_row(self):
        posts = [make_post("same", published_at="garbage"), make_post("same")]
        assert len(valid(posts)) == 1
        assert len(valid(list(reversed(posts)))) == 1

    def test_missing_timestamp_duplicate_does_not_suppress_valid_row(self):
        posts = [make_post("same", published_at=MISSING), make_post("same")]
        assert len(valid(posts)) == 1

    UUID_VALUE = uuid.UUID("12345678-1234-5678-1234-567812345678")

    @pytest.mark.parametrize(
        "variant",
        [
            UUID_VALUE,
            str(UUID_VALUE),
            str(UUID_VALUE).upper(),
            UUID_VALUE.hex,
            UUID_VALUE.hex.upper(),
        ],
    )
    def test_uuid_object_and_equivalent_strings_deduplicate_together(self, variant):
        posts = [make_post(self.UUID_VALUE), make_post(variant)]
        assert len(valid(posts)) == 1
        assert len(valid(list(reversed(posts)))) == 1

    def test_all_uuid_forms_collapse_into_one_post(self):
        u = self.UUID_VALUE
        ids = [u, str(u), str(u).upper(), u.hex, u.hex.upper()]
        assert len(valid([make_post(i) for i in ids])) == 1

    def test_different_uuids_are_not_merged(self):
        other = uuid.UUID("87654321-4321-8765-4321-876543218765")
        posts = [make_post(self.UUID_VALUE), make_post(str(other))]
        assert len(valid(posts)) == 2

    def test_identical_non_uuid_strings_deduplicate(self):
        assert len(valid([make_post("abc"), make_post("abc")])) == 1

    @pytest.mark.parametrize(
        "first,second", [("abc", "ABC"), ("abc", "abc "), ("post-1", "post-2")]
    )
    def test_non_uuid_strings_are_compared_exactly(self, first, second):
        assert len(valid([make_post(first), make_post(second)])) == 2

    def test_non_uuid_string_does_not_collide_with_uuid(self):
        posts = [make_post("not-a-uuid"), make_post(self.UUID_VALUE)]
        assert len(valid(posts)) == 2

    @pytest.mark.parametrize(
        "bad_id",
        [MISSING, None, "", "   ", True, False, 1, 0, 1.5, [], ["a"], {}, {"a": 1}],
    )
    def test_unusable_ids_are_not_deduplicated(self, bad_id):
        posts = [make_post(bad_id), make_post(bad_id)]
        assert len(valid(posts)) == 2

    def test_boolean_and_integer_ids_do_not_collide(self):
        posts = [make_post(True), make_post(1)]
        assert len(valid(posts)) == 2

    def test_unhashable_ids_do_not_crash(self):
        posts = [make_post([1, 2]), make_post({"k": "v"}), make_post("ok")]
        assert len(valid(posts)) == 3

    # ---- deterministic winner rule ----

    @staticmethod
    def _winner(rows):
        """Return the single surviving post; assert order independence."""
        forward = valid(rows)
        backward = valid(list(reversed(rows)))
        assert len(forward) == len(backward) == 1
        assert forward[0] == backward[0]
        return forward[0]

    def test_earliest_timestamp_wins(self):
        winner = self._winner(
            [
                make_post("x", published_at="2024-01-01T10:00:00Z", post_type="video"),
                make_post("x", published_at="2024-01-01T08:00:00Z", post_type="image"),
            ]
        )
        assert winner.published_at == datetime(2024, 1, 1, 8, 0, tzinfo=UTC)
        assert winner.post_type == "image"

    def test_earliest_timestamp_beats_known_type(self):
        winner = self._winner(
            [
                make_post("x", published_at="2024-01-01T10:00:00Z", post_type="image"),
                make_post("x", published_at="2024-01-01T08:00:00Z", post_type=None),
            ]
        )
        assert winner.published_at == datetime(2024, 1, 1, 8, 0, tzinfo=UTC)
        assert winner.post_type == "unknown"

    def test_known_type_beats_unknown_when_timestamps_tie(self):
        winner = self._winner(
            [
                make_post("x", post_type=None),
                make_post("x", post_type="video"),
            ]
        )
        assert winner.post_type == "video"

    def test_alphabetically_smallest_type_wins_final_tie(self):
        winner = self._winner(
            [
                make_post("x", post_type="video"),
                make_post("x", post_type="image"),
                make_post("x", post_type="reel"),
            ]
        )
        assert winner.post_type == "image"

    def test_tiebreak_uses_normalized_type(self):
        winner = self._winner(
            [
                make_post("x", post_type="  VIDEO "),
                make_post("x", post_type="Image"),
            ]
        )
        assert winner.post_type == "image"

    def test_winner_rule_applies_to_equivalent_uuid_forms(self):
        u = uuid.UUID("12345678-1234-5678-1234-567812345678")
        winner = self._winner(
            [
                make_post(str(u).upper(), published_at="2024-01-02T10:00:00Z", post_type="video"),
                make_post(u, published_at="2024-01-01T10:00:00Z", post_type="image"),
            ]
        )
        assert winner.post_type == "image"
        assert winner.local_date == date(2024, 1, 1)


# --------------------------------------------------------------------------
# Timezone handling
# --------------------------------------------------------------------------


class TestTimezones:
    LATE_UTC_POST = "2024-01-01T20:00:00Z"  # 2024-01-02 01:30 in Asia/Kolkata

    def test_utc_bucketing(self):
        result = calculate_posting_habits([make_post(published_at=self.LATE_UTC_POST)], tz=UTC)
        assert result.period_start == date(2024, 1, 1)
        assert result.period_end == date(2024, 1, 1)

    def test_zoneinfo_bucketing(self):
        result = calculate_posting_habits([make_post(published_at=self.LATE_UTC_POST)], tz=KOLKATA)
        assert result.period_start == date(2024, 1, 2)
        assert result.period_end == date(2024, 1, 2)

    def test_extract_uses_supplied_timezone(self):
        [utc_post] = valid([make_post(published_at=self.LATE_UTC_POST)], UTC)
        [ist_post] = valid([make_post(published_at=self.LATE_UTC_POST)], KOLKATA)
        assert utc_post.local_date == date(2024, 1, 1)
        assert ist_post.local_date == date(2024, 1, 2)
        assert utc_post.published_at == ist_post.published_at

    def test_fixed_offset_timezone_is_accepted(self):
        tz = timezone(timedelta(hours=5, minutes=30))
        result = calculate_posting_habits([make_post(published_at=self.LATE_UTC_POST)], tz=tz)
        assert result.period_start == date(2024, 1, 2)

    def test_timezone_affects_active_days(self):
        posts = [
            make_post("a", published_at="2024-01-01T10:00:00Z"),
            make_post("b", published_at="2024-01-01T20:00:00Z"),
        ]
        assert calculate_posting_habits(posts, tz=UTC).consistency.active_posting_days == 1
        assert calculate_posting_habits(posts, tz=KOLKATA).consistency.active_posting_days == 2

    @pytest.mark.parametrize("bad_tz", ["UTC", "Asia/Kolkata", None, 5, 1.5, [], {}])
    def test_non_tzinfo_values_raise_type_error(self, bad_tz):
        with pytest.raises(TypeError, match="tz"):
            calculate_posting_habits([make_post()], tz=bad_tz)

    def test_bare_tzinfo_raises_value_error(self):
        with pytest.raises(ValueError, match="tz"):
            calculate_posting_habits([make_post()], tz=tzinfo())

    def test_tzinfo_without_utc_offset_raises_value_error(self):
        with pytest.raises(ValueError, match="tz"):
            calculate_posting_habits([make_post()], tz=_NoOffsetTZ())

    def test_timezone_is_validated_even_for_empty_input(self):
        with pytest.raises(TypeError):
            calculate_posting_habits([], tz="UTC")


# --------------------------------------------------------------------------
# Periods and bounds
# --------------------------------------------------------------------------


class TestPeriods:
    @staticmethod
    def _posts():
        return [
            make_post("a", published_at="2024-01-01T10:00:00Z"),
            make_post("b", published_at="2024-01-05T10:00:00Z"),
            make_post("c", published_at="2024-01-10T10:00:00Z"),
        ]

    def test_default_period_comes_from_first_and_last_post(self):
        result = calculate_posting_habits(self._posts())
        assert result.period_start == date(2024, 1, 1)
        assert result.period_end == date(2024, 1, 10)
        assert result.consistency.total_days == 10

    def test_date_bounds_are_inclusive(self):
        result = calculate_posting_habits(
            self._posts(), period_start=date(2024, 1, 1), period_end=date(2024, 1, 5)
        )
        assert result.frequency.total_published_posts == 2
        assert result.consistency.total_days == 5

    def test_single_day_period_is_inclusive_on_both_ends(self):
        result = calculate_posting_habits(
            self._posts(), period_start=date(2024, 1, 5), period_end=date(2024, 1, 5)
        )
        assert result.frequency.total_published_posts == 1
        assert result.consistency.total_days == 1
        assert result.consistency.consistency_percentage == 100.0

    def test_datetime_bounds_work(self):
        result = calculate_posting_habits(
            self._posts(),
            period_start=datetime(2024, 1, 1, 0, 0, tzinfo=UTC),
            period_end=datetime(2024, 1, 5, 0, 0, tzinfo=UTC),
        )
        assert result.frequency.total_published_posts == 2
        assert result.period_start == date(2024, 1, 1)
        assert result.period_end == date(2024, 1, 5)

    def test_end_datetime_early_in_day_still_includes_whole_day(self):
        posts = [make_post("late", published_at="2024-01-05T23:00:00Z")]
        result = calculate_posting_habits(
            posts,
            period_start=datetime(2024, 1, 1, 0, 0, tzinfo=UTC),
            period_end=datetime(2024, 1, 5, 0, 0, tzinfo=UTC),
        )
        assert result.frequency.total_published_posts == 1

    def test_naive_datetime_bounds_are_treated_as_utc(self):
        result = calculate_posting_habits(
            self._posts(),
            period_start=datetime(2024, 1, 1, 12, 0),
            period_end=datetime(2024, 1, 5, 12, 0),
        )
        assert result.period_start == date(2024, 1, 1)
        assert result.period_end == date(2024, 1, 5)
        assert result.frequency.total_published_posts == 2

    def test_naive_datetime_bound_is_converted_to_local_date(self):
        # 2024-01-01 20:00 naive -> UTC -> 2024-01-02 01:30 in Kolkata
        result = calculate_posting_habits(
            self._posts(),
            period_start=datetime(2024, 1, 1, 20, 0),
            period_end=date(2024, 1, 5),
            tz=KOLKATA,
        )
        assert result.period_start == date(2024, 1, 2)
        assert result.consistency.total_days == 4

    def test_aware_offset_datetime_bound_is_converted(self):
        start = datetime(2024, 1, 1, 23, 0, tzinfo=timezone(timedelta(hours=-5)))  # Jan 2 04:00 UTC
        result = calculate_posting_habits(
            self._posts(), period_start=start, period_end=date(2024, 1, 10)
        )
        assert result.period_start == date(2024, 1, 2)
        assert result.frequency.total_published_posts == 2

    def test_tzinfo_without_offset_bound_is_treated_as_utc(self):
        start = datetime(2024, 1, 1, 12, 0, tzinfo=_NoOffsetTZ())
        result = calculate_posting_habits(
            self._posts(), period_start=start, period_end=date(2024, 1, 10)
        )
        assert result.period_start == date(2024, 1, 1)

    def test_date_bounds_are_local_calendar_days(self):
        posts = [make_post(published_at="2024-01-01T20:00:00Z")]  # Jan 2 local in Kolkata
        bounds = {"period_start": date(2024, 1, 2), "period_end": date(2024, 1, 2)}
        assert (
            calculate_posting_habits(posts, tz=KOLKATA, **bounds).frequency.total_published_posts
            == 1
        )
        assert (
            calculate_posting_habits(posts, tz=UTC, **bounds).frequency.total_published_posts == 0
        )

    def test_only_start_bound_infers_end_from_last_post(self):
        result = calculate_posting_habits(self._posts(), period_start=date(2024, 1, 5))
        assert result.period_start == date(2024, 1, 5)
        assert result.period_end == date(2024, 1, 10)
        assert result.frequency.total_published_posts == 2

    def test_only_end_bound_infers_start_from_first_post(self):
        result = calculate_posting_habits(self._posts(), period_end=date(2024, 1, 5))
        assert result.period_start == date(2024, 1, 1)
        assert result.period_end == date(2024, 1, 5)
        assert result.frequency.total_published_posts == 2

    def test_reversed_date_bounds_raise_value_error(self):
        with pytest.raises(ValueError, match="period_start"):
            calculate_posting_habits(
                self._posts(), period_start=date(2024, 1, 5), period_end=date(2024, 1, 1)
            )

    def test_reversed_datetime_bounds_raise_value_error(self):
        with pytest.raises(ValueError, match="period_start"):
            calculate_posting_habits(
                self._posts(),
                period_start=datetime(2024, 1, 5, tzinfo=UTC),
                period_end=datetime(2024, 1, 1, tzinfo=UTC),
            )

    def test_reversed_bounds_raise_even_without_posts(self):
        with pytest.raises(ValueError):
            calculate_posting_habits([], period_start=date(2024, 1, 5), period_end=date(2024, 1, 1))

    @pytest.mark.parametrize("bad_bound", ["2024-01-01", 20240101, 1.5, []])
    def test_invalid_bound_type_raises_type_error(self, bad_bound):
        with pytest.raises(TypeError):
            calculate_posting_habits(self._posts(), period_start=bad_bound)

    def test_explicit_period_without_matching_posts_keeps_dates_and_day_count(self):
        result = calculate_posting_habits(
            self._posts(), period_start=date(2024, 3, 1), period_end=date(2024, 3, 14)
        )
        assert result.period_start == date(2024, 3, 1)
        assert result.period_end == date(2024, 3, 14)
        assert result.consistency.total_days == 14
        assert result.consistency.active_posting_days == 0
        assert result.consistency.consistency_percentage == 0.0
        assert result.frequency.total_published_posts == 0
        assert result.frequency.avg_posts_per_day == 0.0
        assert result.frequency.avg_posts_per_week == 0.0
        assert result.content_type_mix == []
        assert result.gaps.gap_count == 0

    def test_explicit_empty_period_has_zero_count_weekly_trend(self):
        # 2024-01-01 is a Monday, so 14 days cover exactly two ISO weeks.
        result = calculate_posting_habits(
            [], period_start=date(2024, 1, 1), period_end=date(2024, 1, 14)
        )
        assert result.consistency.total_days == 14
        assert [(w.week_start, w.week_end, w.post_count) for w in result.weekly_trend] == [
            (date(2024, 1, 1), date(2024, 1, 7), 0),
            (date(2024, 1, 8), date(2024, 1, 14), 0),
        ]

    def test_no_posts_and_no_bounds_produces_zero_days(self):
        result = calculate_posting_habits([])
        assert result.period_start is None
        assert result.period_end is None
        assert result.consistency.total_days == 0
        assert result.consistency.active_posting_days == 0
        assert result.consistency.consistency_percentage == 0.0
        assert result.frequency.total_published_posts == 0
        assert result.frequency.avg_posts_per_day == 0.0
        assert result.frequency.avg_posts_per_week == 0.0
        assert result.content_type_mix == []
        assert result.weekly_trend == []
        assert result.gaps.gap_count == 0

    def test_only_invalid_posts_and_no_bounds_produces_zero_days(self):
        posts = [make_post(status="draft"), make_post("x", published_at="garbage")]
        result = calculate_posting_habits(posts)
        assert result.consistency.total_days == 0
        assert result.period_start is None

    def test_one_bound_and_no_posts_cannot_infer_period(self):
        result = calculate_posting_habits([], period_start=date(2024, 1, 1))
        assert result.period_start == date(2024, 1, 1)
        assert result.period_end is None
        assert result.consistency.total_days == 0
        assert result.weekly_trend == []

    # ---- resolve_period / count_period_days ----

    def test_resolve_period_fills_missing_bounds_from_posts(self):
        posts = valid(self._posts())
        assert resolve_period(posts, None, None) == (date(2024, 1, 1), date(2024, 1, 10))

    def test_resolve_period_keeps_explicit_bounds(self):
        posts = valid(self._posts())
        start, end = date(2023, 12, 1), date(2024, 2, 1)
        assert resolve_period(posts, start, end) == (start, end)

    def test_resolve_period_keeps_explicit_bounds_without_posts(self):
        start, end = date(2024, 1, 1), date(2024, 1, 7)
        assert resolve_period([], start, end) == (start, end)

    def test_resolve_period_without_posts_or_bounds(self):
        assert resolve_period([], None, None) == (None, None)

    def test_resolve_period_reversed_raises(self):
        with pytest.raises(ValueError):
            resolve_period([], date(2024, 1, 5), date(2024, 1, 1))

    def test_count_period_days_is_inclusive(self):
        assert count_period_days(date(2024, 1, 1), date(2024, 1, 1)) == 1
        assert count_period_days(date(2024, 1, 1), date(2024, 1, 10)) == 10
        assert count_period_days(date(2024, 2, 28), date(2024, 3, 1)) == 3  # leap year

    def test_count_period_days_unknown_period_is_zero(self):
        assert count_period_days(None, None) == 0
        assert count_period_days(date(2024, 1, 1), None) == 0
        assert count_period_days(None, date(2024, 1, 1)) == 0


# --------------------------------------------------------------------------
# Frequency
# --------------------------------------------------------------------------


class TestFrequency:
    def test_daily_and_weekly_averages(self):
        result = calculate_frequency(14, 7)
        assert result == PostingFrequency(14, pytest.approx(2.0), pytest.approx(14.0))

    def test_fractional_averages(self):
        result = calculate_frequency(10, 4)
        assert result.avg_posts_per_day == pytest.approx(2.5)
        assert result.avg_posts_per_week == pytest.approx(17.5)

    def test_rounding_to_four_decimals(self):
        result = calculate_frequency(1, 3)
        assert result.avg_posts_per_day == pytest.approx(0.3333)
        assert result.avg_posts_per_week == pytest.approx(2.3333)

    def test_zero_posts(self):
        result = calculate_frequency(0, 10)
        assert result.total_published_posts == 0
        assert result.avg_posts_per_day == 0.0
        assert result.avg_posts_per_week == 0.0

    def test_zero_days_does_not_divide_by_zero(self):
        result = calculate_frequency(5, 0)
        assert result.total_published_posts == 5
        assert result.avg_posts_per_day == 0.0
        assert result.avg_posts_per_week == 0.0

    def test_through_entry_point(self):
        posts = make_posts([f"2024-01-0{d}T10:00:00Z" for d in range(1, 8)])
        result = calculate_posting_habits(posts)
        assert result.frequency.total_published_posts == 7
        assert result.frequency.avg_posts_per_day == pytest.approx(1.0)
        assert result.frequency.avg_posts_per_week == pytest.approx(7.0)


# --------------------------------------------------------------------------
# Consistency
# --------------------------------------------------------------------------


class TestConsistency:
    def test_counts_distinct_active_days(self):
        posts = valid(
            make_posts(
                [
                    "2024-01-01T08:00:00Z",
                    "2024-01-01T12:00:00Z",
                    "2024-01-01T18:00:00Z",
                    "2024-01-03T09:00:00Z",
                ]
            )
        )
        result = calculate_consistency(posts, total_days=5)
        assert result.active_posting_days == 2
        assert result.total_days == 5
        assert result.consistency_percentage == pytest.approx(40.0)

    def test_every_day_active_is_100_percent(self):
        posts = valid(make_posts([f"2024-01-0{d}T10:00:00Z" for d in range(1, 6)]))
        assert calculate_consistency(posts, 5).consistency_percentage == pytest.approx(100.0)

    def test_percentage_rounds_to_two_decimals(self):
        posts = valid(make_posts(["2024-01-01T10:00:00Z"]))
        assert calculate_consistency(posts, 3).consistency_percentage == pytest.approx(33.33)

    def test_zero_total_days_is_safe(self):
        result = calculate_consistency([], 0)
        assert result == PostingConsistency(0, 0, 0.0)

    def test_no_posts_in_a_real_period(self):
        result = calculate_consistency([], 7)
        assert result.active_posting_days == 0
        assert result.consistency_percentage == 0.0

    def test_active_days_use_local_dates(self):
        posts = make_posts(["2024-01-01T10:00:00Z", "2024-01-01T20:00:00Z"])
        assert calculate_consistency(valid(posts, UTC), 2).active_posting_days == 1
        assert calculate_consistency(valid(posts, KOLKATA), 2).active_posting_days == 2


# --------------------------------------------------------------------------
# Content-type mix
# --------------------------------------------------------------------------


class TestContentTypeMix:
    @staticmethod
    def _typed_posts(types):
        return [
            make_post(post_id=f"p{i}", published_at=f"2024-01-{i + 1:02d}T10:00:00Z", post_type=t)
            for i, t in enumerate(types)
        ]

    def test_counts_and_percentages(self):
        posts = valid(self._typed_posts(["image", "image", "image", "video", "video", None]))
        assert calculate_content_type_mix(posts) == [
            ContentTypeShare("image", 3, pytest.approx(50.0)),
            ContentTypeShare("video", 2, pytest.approx(33.33)),
            ContentTypeShare("unknown", 1, pytest.approx(16.67)),
        ]

    def test_ordering_is_count_descending_then_name(self):
        posts = valid(self._typed_posts(["reel", "reel", "image", "image", "carousel"]))
        mix = calculate_content_type_mix(posts)
        assert [(m.post_type, m.count) for m in mix] == [("image", 2), ("reel", 2), ("carousel", 1)]

    def test_ordering_is_independent_of_input_order(self):
        types = ["reel", "image", "carousel", "reel", "image"]
        forward = calculate_content_type_mix(valid(self._typed_posts(types)))
        backward = calculate_content_type_mix(valid(self._typed_posts(list(reversed(types)))))
        assert [m.post_type for m in forward] == [m.post_type for m in backward]

    def test_null_missing_and_blank_types_group_as_unknown(self):
        posts = valid(self._typed_posts([None, "", "   ", MISSING]))
        mix = calculate_content_type_mix(posts)
        assert mix == [ContentTypeShare("unknown", 4, pytest.approx(100.0))]

    def test_types_differing_only_by_case_or_spacing_merge(self):
        posts = valid(self._typed_posts(["Image", "image", " IMAGE "]))
        mix = calculate_content_type_mix(posts)
        assert mix == [ContentTypeShare("image", 3, pytest.approx(100.0))]

    def test_empty_input(self):
        assert calculate_content_type_mix([]) == []

    def test_percentages_sum_to_roughly_100(self):
        posts = valid(self._typed_posts(["a", "b", "c"]))
        total = sum(m.percentage for m in calculate_content_type_mix(posts))
        assert total == pytest.approx(100.0, abs=0.05)


# --------------------------------------------------------------------------
# Posting gaps
# --------------------------------------------------------------------------


class TestPostingGaps:
    BASE = datetime(2024, 1, 1, tzinfo=UTC)

    def test_hours_and_days_metrics(self):
        # gaps: 12h, 24h, 72h
        posts = valid(make_posts(hours_after(self.BASE, [0, 12, 36, 108])))
        gaps = calculate_posting_gaps(posts)
        assert gaps.gap_count == 3
        assert gaps.average_gap_hours == pytest.approx(36.0)
        assert gaps.median_gap_hours == pytest.approx(24.0)
        assert gaps.longest_gap_hours == pytest.approx(72.0)
        assert gaps.average_gap_days == pytest.approx(1.5)
        assert gaps.median_gap_days == pytest.approx(1.0)
        assert gaps.longest_gap_days == pytest.approx(3.0)

    def test_even_number_of_gaps_uses_mean_of_middle_values(self):
        # gaps: 2h, 4h, 6h, 8h -> median 5h
        posts = valid(make_posts(hours_after(self.BASE, [0, 2, 6, 12, 20])))
        gaps = calculate_posting_gaps(posts)
        assert gaps.gap_count == 4
        assert gaps.average_gap_hours == pytest.approx(5.0)
        assert gaps.median_gap_hours == pytest.approx(5.0)
        assert gaps.longest_gap_hours == pytest.approx(8.0)
        assert gaps.average_gap_days == pytest.approx(0.21)
        assert gaps.median_gap_days == pytest.approx(0.21)
        assert gaps.longest_gap_days == pytest.approx(0.33)

    def test_gaps_use_exact_timestamps_not_calendar_days(self):
        # Same calendar day, six hours apart.
        posts = valid(make_posts(hours_after(self.BASE, [1, 7])))
        gaps = calculate_posting_gaps(posts)
        assert gaps.gap_count == 1
        assert gaps.average_gap_hours == pytest.approx(6.0)
        assert gaps.longest_gap_days == pytest.approx(0.25)

    def test_gap_across_midnight_is_short(self):
        posts = valid(make_posts(["2024-01-01T23:00:00Z", "2024-01-02T01:00:00Z"]))
        assert calculate_posting_gaps(posts).longest_gap_hours == pytest.approx(2.0)

    def test_gaps_are_independent_of_input_order(self):
        stamps = hours_after(self.BASE, [0, 12, 36, 108])
        forward = calculate_posting_gaps(valid(make_posts(stamps)))
        shuffled = calculate_posting_gaps(
            valid(make_posts([stamps[2], stamps[0], stamps[3], stamps[1]]))
        )
        assert forward == shuffled

    def test_gaps_are_not_affected_by_display_timezone(self):
        stamps = hours_after(self.BASE, [0, 12, 36])
        assert calculate_posting_gaps(valid(make_posts(stamps), UTC)) == calculate_posting_gaps(
            valid(make_posts(stamps), KOLKATA)
        )

    @pytest.mark.parametrize("count", [0, 1])
    def test_fewer_than_two_posts_produce_empty_gaps(self, count):
        posts = valid(make_posts(hours_after(self.BASE, [0])[:count]))
        gaps = calculate_posting_gaps(posts)
        assert gaps == PostingGaps(0, None, None, None, None, None, None)

    def test_empty_gaps_through_entry_point(self):
        result = calculate_posting_habits([make_post()])
        assert result.gaps.gap_count == 0
        assert result.gaps.average_gap_hours is None
        assert result.gaps.median_gap_hours is None
        assert result.gaps.longest_gap_hours is None

    def test_duplicates_do_not_create_zero_length_gaps(self):
        posts = valid(
            [
                make_post("a", published_at="2024-01-01T00:00:00Z"),
                make_post("a", published_at="2024-01-01T00:00:00Z"),
                make_post("b", published_at="2024-01-01T10:00:00Z"),
            ]
        )
        gaps = calculate_posting_gaps(posts)
        assert gaps.gap_count == 1
        assert gaps.longest_gap_hours == pytest.approx(10.0)


# --------------------------------------------------------------------------
# Weekly trend
# --------------------------------------------------------------------------


class TestWeeklyTrend:
    def test_weeks_start_on_monday_and_include_zero_weeks(self):
        # 2024-01-01 is Monday; Jan 7 is Sunday (same week); Jan 15 week is empty.
        posts = valid(
            make_posts(
                [
                    "2024-01-01T10:00:00Z",
                    "2024-01-07T10:00:00Z",
                    "2024-01-08T10:00:00Z",
                    "2024-01-22T10:00:00Z",
                ]
            )
        )
        trend = calculate_weekly_trend(posts, date(2024, 1, 1), date(2024, 1, 22))
        assert trend == [
            WeeklyTrendPoint(date(2024, 1, 1), date(2024, 1, 7), 2),
            WeeklyTrendPoint(date(2024, 1, 8), date(2024, 1, 14), 1),
            WeeklyTrendPoint(date(2024, 1, 15), date(2024, 1, 21), 0),
            WeeklyTrendPoint(date(2024, 1, 22), date(2024, 1, 28), 1),
        ]

    def test_all_week_starts_are_mondays_and_week_end_is_sunday(self):
        trend = calculate_weekly_trend([], date(2024, 1, 3), date(2024, 2, 20))
        assert trend
        for point in trend:
            assert point.week_start.weekday() == 0
            assert point.week_end.weekday() == 6
            assert point.week_end - point.week_start == timedelta(days=6)

    def test_period_starting_mid_week_begins_at_that_weeks_monday(self):
        trend = calculate_weekly_trend([], date(2024, 1, 3), date(2024, 1, 3))  # Wednesday
        assert trend == [WeeklyTrendPoint(date(2024, 1, 1), date(2024, 1, 7), 0)]

    def test_sunday_post_belongs_to_preceding_monday_week(self):
        posts = valid(make_posts(["2024-01-07T23:00:00Z"]))
        trend = calculate_weekly_trend(posts, date(2024, 1, 7), date(2024, 1, 7))
        assert trend == [WeeklyTrendPoint(date(2024, 1, 1), date(2024, 1, 7), 1)]

    def test_week_spanning_year_boundary(self):
        posts = valid(make_posts(["2024-12-31T10:00:00Z", "2025-01-02T10:00:00Z"]))
        trend = calculate_weekly_trend(posts, date(2024, 12, 31), date(2025, 1, 2))
        assert trend == [WeeklyTrendPoint(date(2024, 12, 30), date(2025, 1, 5), 2)]

    def test_missing_bounds_return_empty_trend(self):
        assert calculate_weekly_trend([], None, None) == []
        assert calculate_weekly_trend([], date(2024, 1, 1), None) == []
        assert calculate_weekly_trend([], None, date(2024, 1, 1)) == []

    def test_trend_uses_local_dates(self):
        # 2024-01-07 20:00Z (Sunday UTC) is Monday 2024-01-08 01:30 in Kolkata.
        posts = make_posts(["2024-01-07T20:00:00Z"])
        utc_result = calculate_posting_habits(posts, tz=UTC)
        ist_result = calculate_posting_habits(posts, tz=KOLKATA)
        assert utc_result.weekly_trend[0].week_start == date(2024, 1, 1)
        assert ist_result.weekly_trend[0].week_start == date(2024, 1, 8)

    def test_trend_totals_match_total_posts(self):
        posts = make_posts([f"2024-01-{d:02d}T10:00:00Z" for d in (1, 2, 9, 10, 11, 25)])
        result = calculate_posting_habits(posts)
        assert (
            sum(p.post_count for p in result.weekly_trend) == result.frequency.total_published_posts
        )


# --------------------------------------------------------------------------
# Output structure and serialization
# --------------------------------------------------------------------------


class TestOutput:
    @staticmethod
    def _result():
        posts = [
            make_post("a", published_at="2024-01-01T08:00:00Z", post_type="image"),
            make_post("b", published_at="2024-01-03T08:00:00Z", post_type="video"),
            make_post("c", published_at="2024-01-09T08:00:00Z", post_type=None),
        ]
        return calculate_posting_habits(posts)

    def test_to_dict_serializes_dates_as_iso_strings(self):
        data = self._result().to_dict()
        assert data["period_start"] == "2024-01-01"
        assert data["period_end"] == "2024-01-09"
        assert data["weekly_trend"] == [
            {"week_start": "2024-01-01", "week_end": "2024-01-07", "post_count": 2},
            {"week_start": "2024-01-08", "week_end": "2024-01-14", "post_count": 1},
        ]

    def test_to_dict_is_json_serializable(self):
        decoded = json.loads(json.dumps(self._result().to_dict()))
        assert decoded["period_start"] == "2024-01-01"

    def test_to_dict_with_no_period_keeps_none(self):
        data = calculate_posting_habits([]).to_dict()
        assert data["period_start"] is None
        assert data["period_end"] is None
        assert data["weekly_trend"] == []
        assert data["content_type_mix"] == []
        json.dumps(data)

    def test_to_dict_nested_values(self):
        data = self._result().to_dict()
        assert data["frequency"]["total_published_posts"] == 3
        assert data["consistency"]["active_posting_days"] == 3
        assert [m["post_type"] for m in data["content_type_mix"]] == ["image", "unknown", "video"]
        assert data["gaps"]["gap_count"] == 2

    def test_top_level_field_names_are_unchanged(self):
        assert [f.name for f in fields(PostingHabits)] == [
            "period_start",
            "period_end",
            "frequency",
            "consistency",
            "content_type_mix",
            "gaps",
            "weekly_trend",
        ]
        assert set(self._result().to_dict()) == {
            "period_start",
            "period_end",
            "frequency",
            "consistency",
            "content_type_mix",
            "gaps",
            "weekly_trend",
        }

    def test_nested_dataclass_field_names_are_unchanged(self):
        assert [f.name for f in fields(PostingFrequency)] == [
            "total_published_posts",
            "avg_posts_per_day",
            "avg_posts_per_week",
        ]
        assert [f.name for f in fields(PostingConsistency)] == [
            "active_posting_days",
            "total_days",
            "consistency_percentage",
        ]
        assert [f.name for f in fields(ContentTypeShare)] == ["post_type", "count", "percentage"]
        assert [f.name for f in fields(PostingGaps)] == [
            "gap_count",
            "average_gap_hours",
            "median_gap_hours",
            "longest_gap_hours",
            "average_gap_days",
            "median_gap_days",
            "longest_gap_days",
        ]
        assert [f.name for f in fields(WeeklyTrendPoint)] == [
            "week_start",
            "week_end",
            "post_count",
        ]

    def test_result_types(self):
        result = self._result()
        assert isinstance(result, PostingHabits)
        assert isinstance(result.frequency, PostingFrequency)
        assert isinstance(result.consistency, PostingConsistency)
        assert isinstance(result.gaps, PostingGaps)
        assert all(isinstance(m, ContentTypeShare) for m in result.content_type_mix)
        assert all(isinstance(w, WeeklyTrendPoint) for w in result.weekly_trend)

    def test_results_are_immutable(self):
        result = self._result()
        with pytest.raises(FrozenInstanceError):
            result.period_start = date(2000, 1, 1)
        with pytest.raises(FrozenInstanceError):
            result.frequency.total_published_posts = 99


# --------------------------------------------------------------------------
# End-to-end scenario
# --------------------------------------------------------------------------


class TestEndToEnd:
    def test_realistic_joined_rows_scenario(self):
        posts = [
            # p1 appears twice, as joined metric-snapshot rows would
            make_post(
                "p1", published_at="2024-01-01T08:00:00Z", post_type="image", metrics={"views": 1}
            ),
            make_post(
                "p1", published_at="2024-01-01T08:00:00Z", post_type="image", metrics={"views": 9}
            ),
            make_post("p2", published_at="2024-01-01T18:00:00Z", post_type="video"),
            make_post("p3", published_at="2024-01-03T09:00:00Z", post_type="image"),
            make_post("p4", published_at="2024-01-08T09:00:00Z", post_type=None),
            # excluded rows
            make_post("p5", published_at="2024-01-09T09:00:00Z", status="draft"),
            make_post("p6", published_at="garbage"),
            make_post("p7", published_at=None),
        ]
        result = calculate_posting_habits(
            posts, period_start=date(2024, 1, 1), period_end=date(2024, 1, 14)
        )

        assert result.period_start == date(2024, 1, 1)
        assert result.period_end == date(2024, 1, 14)

        assert result.frequency.total_published_posts == 4
        assert result.frequency.avg_posts_per_day == pytest.approx(0.2857)
        assert result.frequency.avg_posts_per_week == pytest.approx(2.0)

        assert result.consistency.active_posting_days == 3
        assert result.consistency.total_days == 14
        assert result.consistency.consistency_percentage == pytest.approx(21.43)

        assert [(m.post_type, m.count, m.percentage) for m in result.content_type_mix] == [
            ("image", 2, pytest.approx(50.0)),
            ("unknown", 1, pytest.approx(25.0)),
            ("video", 1, pytest.approx(25.0)),
        ]

        # gaps: 10h, 39h, 120h
        assert result.gaps.gap_count == 3
        assert result.gaps.average_gap_hours == pytest.approx(56.33)
        assert result.gaps.median_gap_hours == pytest.approx(39.0)
        assert result.gaps.longest_gap_hours == pytest.approx(120.0)
        assert result.gaps.longest_gap_days == pytest.approx(5.0)

        assert [(w.week_start, w.post_count) for w in result.weekly_trend] == [
            (date(2024, 1, 1), 3),
            (date(2024, 1, 8), 1),
        ]
