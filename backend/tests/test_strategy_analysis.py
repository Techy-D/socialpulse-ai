"""Tests for the strategy engine, using the real upstream analytics."""

import json
from datetime import UTC, date, datetime, timedelta

from metric_fixture_helpers import measured_snapshot

from app.analytics.posting_habits import calculate_posting_habits
from app.analytics.posting_time_analysis import analyze_posting_times
from app.analytics.strategy_analysis import analyze_strategy

START = date(2026, 11, 2)  # Monday
END = date(2026, 11, 22)  # Sunday, three complete weeks


def post(
    day,
    hour=9,
    likes=10,
    platform="instagram",
    post_type="image",
    source="reach",
    metrics=True,
    status="published",
):
    """A post ``day`` days after START; engagement rate equals ``likes``."""
    published = datetime(2026, 11, 2, hour, tzinfo=UTC) + timedelta(days=day)
    snapshot = measured_snapshot({"recorded_at": published.isoformat(), "likes": likes,
                                  "comments": 0, "shares": 0, source: 100})
    return {
        "id": f"{platform}-{day}-{hour}",
        "status": status,
        "published_at": published.isoformat(),
        "platform": platform,
        "post_type": post_type,
        "post_metrics": [snapshot] if metrics else [],
    }


def two_hours(first_likes=10, second_likes=5, **kwargs):
    return [post(day, 9, first_likes, **kwargs) for day in (0, 7, 14)] + [
        post(day, 18, second_likes, **kwargs) for day in (1, 8, 15)
    ]


def inputs(rows, start=START, end=END):
    return calculate_posting_habits(rows, start, end), analyze_posting_times(rows)


def analyze(rows, start=START, end=END):
    return analyze_strategy(*inputs(rows, start, end))


def ids(items):
    return [item.id for item in items]


def codes(items):
    return [item.code for item in items]


# Empty and insufficient data


def test_empty_data():
    result = analyze([], None, None)

    assert (result.status, result.reason) == ("insufficient_data", "no_data")
    assert result.posting_habits.reason == "no_posts"
    assert result.posting_times.reason == "no_posts"
    assert result.strengths == result.weaknesses == result.actions == ()
    assert ids(result.limitations) == [
        "limitation.posting_habits.no_posts",
        "limitation.posting_times.no_posts",
    ]


def test_explicit_empty_period_is_not_reported_as_a_weakness():
    result = analyze([])

    assert result.reason == "no_data"
    assert result.weaknesses == ()
    assert result.actions == ()


def test_unpublished_posts_are_not_eligible():
    result = analyze([post(0, status="draft")])

    assert result.reason == "no_data"
    assert result.posting_times.reason == "no_eligible_posts"


def test_insufficient_weekly_history():
    result = analyze([post(0), post(1)], None, None)

    assert result.posting_habits.reason == "insufficient_history"
    assert result.strengths == result.weaknesses == ()
    assert result.reason == "insufficient_evidence"


def test_missing_metrics_only_suggests_recording_them():
    result = analyze([post(day, metrics=False) for day in (0, 7, 14)])

    assert result.status == "partial"
    assert result.posting_times.reason == "no_platform_has_sufficient_data"
    assert ids(result.actions) == ["action.record_metrics.instagram"]


# Habit findings


def test_inactive_week_is_a_high_priority_weakness():
    result = analyze([post(0), post(14)])

    assert "weakness.inactive_weeks" in ids(result.weaknesses)
    first = result.actions[0]
    assert (first.id, first.priority, first.rank) == ("action.fill_inactive_weeks", "high", 1)
    assert first.finding_ids == ("weakness.inactive_weeks",)


def test_inactive_week_evidence_covers_all_complete_weeks():
    result = analyze([post(0), post(14)])

    finding = next(f for f in result.weaknesses if f.code == "inactive_weeks")
    assert [(e.path, e.value) for e in finding.evidence] == [
        ("weekly_trend.0.week_start", "2026-11-02"),
        ("weekly_trend.0.post_count", 1),
        ("weekly_trend.1.week_start", "2026-11-09"),
        ("weekly_trend.1.post_count", 0),
        ("weekly_trend.2.week_start", "2026-11-16"),
        ("weekly_trend.2.post_count", 1),
    ]


def test_active_every_week_is_a_strength():
    result = analyze([post(day) for day in (0, 7, 14)])

    assert ids(result.strengths) == ["strength.active_every_week"]
    assert result.weaknesses == ()


def test_partial_weeks_are_ignored():
    result = analyze([post(7), post(14)], date(2026, 11, 4), date(2026, 11, 24))

    assert "strength.active_every_week" in ids(result.strengths)
    assert result.weaknesses == ()


def test_weekly_volume_decrease():
    result = analyze([post(day) for day in (0, 1, 2, 7)], START, date(2026, 11, 15))

    assert ids(result.weaknesses) == ["weakness.weekly_volume_down"]
    assert result.actions[0].code == "restore_weekly_volume"


def test_weekly_volume_increase():
    result = analyze([post(day) for day in (0, 7, 8)], START, date(2026, 11, 15))

    assert "strength.weekly_volume_up" in ids(result.strengths)
    assert "restore_weekly_volume" not in codes(result.actions)


# Posting times


def test_leading_hour_finding_and_action():
    result = analyze(two_hours())

    assert result.status == "ok"
    finding = next(f for f in result.strengths if f.code == "leading_posting_hour")
    assert (finding.platform, finding.denominator_source) == ("instagram", "reach")
    assert "09:00" in finding.summary
    assert ids(result.actions) == ["action.test_posting_hour.instagram.reach"]
    assert result.actions[0].finding_ids == (finding.id,)


def test_single_qualifying_hour_is_not_called_best():
    result = analyze([post(day) for day in (0, 7, 14)])

    assert "leading_posting_hour" not in codes(result.strengths)
    assert "single_qualifying_hour" in codes(result.limitations)
    assert result.posting_times.reason == "no_comparable_hours"
    assert ids(result.actions) == ["action.build_hour_sample.instagram.reach"]


def test_tied_hours_have_no_leader():
    result = analyze(two_hours(10, 10))

    assert "leading_posting_hour" not in codes(result.strengths)
    assert "tied_top_hours" in codes(result.limitations)
    assert "test_posting_hour" not in codes(result.actions)


def test_platforms_are_separate_and_rates_do_not_affect_ranking():
    youtube = [post(d, 12, 50, platform="youtube", source="views") for d in (2, 9, 16)]
    youtube += [post(d, 20, 40, platform="youtube", source="views") for d in (3, 10, 17)]

    result = analyze(two_hours() + youtube)

    assert ids(result.actions) == [
        "action.test_posting_hour.instagram.reach",
        "action.test_posting_hour.youtube.views",
    ]
    instagram = next(
        f for f in result.strengths if f.id == "strength.leading_posting_hour.instagram.reach"
    )
    assert "12:00" not in instagram.summary
    assert "20:00" not in instagram.summary


def test_platform_samples_are_not_pooled():
    rows = [post(day, platform=platform) for day in (0, 7) for platform in ("instagram", "youtube")]

    result = analyze(rows, START, date(2026, 11, 15))

    assert "leading_posting_hour" not in codes(result.strengths)
    assert ids(result.actions) == [
        "action.build_hour_sample.instagram",
        "action.build_hour_sample.youtube",
    ]


def test_denominator_samples_are_not_pooled():
    rows = [post(0), post(7), post(14, source="views")]

    result = analyze(rows)

    assert "leading_posting_hour" not in codes(result.strengths)
    assert ids(result.actions) == ["action.build_hour_sample.instagram"]


# Content types


def test_content_type_frequency_implies_no_performance():
    rows = two_hours(post_type="reel")
    rows += [post(2, 7, 1, post_type="carousel")]

    result = analyze(rows)

    text = " ".join(
        [f.summary for f in result.strengths + result.weaknesses]
        + [a.title for a in result.actions]
    ).lower()
    assert "reel" not in text
    assert "carousel" not in text
    assert "content_performance_not_analyzed" in codes(result.limitations)


def test_unknown_post_types_suggest_labelling_only():
    result = analyze([post(day, post_type=None) for day in (0, 7, 14)])

    assert "unknown_post_types" in codes(result.limitations)
    action = next(a for a in result.actions if a.code == "label_post_types")
    assert action.priority == "low"


# Evidence and determinism


def mixed_rows():
    rows = [post(day, 9, 10) for day in (0, 1, 2)]
    rows += [post(day, 18, 5) for day in (14, 15, 16)]
    rows += [post(17, platform="youtube", post_type=None, metrics=False)]
    return rows


def test_every_evidence_reference_matches_its_input():
    habits, times = inputs(mixed_rows())
    sources = {
        "posting_habits": habits.to_dict(),
        "posting_time_analysis": times.to_dict(),
    }
    result = analyze_strategy(habits, times)
    findings = result.strengths + result.weaknesses

    for item in findings + result.limitations + result.actions:
        assert item.evidence, item.id
        for evidence in item.evidence:
            value = sources[evidence.source]
            for key in evidence.path.split("."):
                value = value[int(key)] if isinstance(value, (list, tuple)) else value[key]
            assert value == evidence.value, evidence.path

    finding_ids = set(ids(findings))
    for action in result.actions:
        assert set(action.finding_ids) <= finding_ids


def test_ranking_and_output_are_deterministic():
    rows = mixed_rows()
    result = analyze(rows)

    assert result.to_dict() == analyze(list(reversed(rows))).to_dict()
    assert ids(result.actions) == [
        "action.fill_inactive_weeks",
        "action.test_posting_hour.instagram.reach",
        "action.record_metrics.youtube",
        "action.label_post_types",
    ]
    assert [a.rank for a in result.actions] == [1, 2, 3, 4]
    all_ids = ids(result.strengths + result.weaknesses + result.limitations + result.actions)
    assert len(all_ids) == len(set(all_ids))
    json.dumps(result.to_dict())
