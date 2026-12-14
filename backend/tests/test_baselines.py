import json
from pathlib import Path

import pytest

from app.analytics.baselines import calculate_baselines


def make_post(post_id, views, topic="education", published_at="2026-12-10T09:00:00"):
    return {
        "id": post_id,
        "account_id": "account-1",
        "platform": "instagram",
        "format": "image",
        "topic": topic,
        "published_at": published_at,
        "views": views,
        "reach": views,
        "impressions": views,
        "likes": 10,
        "comments": 2,
        "shares": 1,
    }


def test_calculates_hand_checked_baseline_statistics():
    posts = [
        make_post("post-1", 0),
        make_post("post-2", 100),
        make_post("post-3", 100),
        make_post("post-4", 100),
        make_post("post-5", 100),
    ]

    result = calculate_baselines(posts)

    assert result["status"] == "ok"
    assert len(result["groups"]) == 1

    views = result["groups"][0]["metrics"]["views"]

    assert views["sample_size"] == 5
    assert views["mean"] == pytest.approx(80)
    assert views["median"] == pytest.approx(100)
    assert views["std_dev"] == pytest.approx(40)
    assert views["p25"] == pytest.approx(100)
    assert views["p75"] == pytest.approx(100)
    assert views["p90"] == pytest.approx(100)


def test_flags_unusually_weak_and_strong_posts():
    # Check unusually weak performance.
    weak_posts = [
        make_post("post-1", 0),
        make_post("post-2", 100),
        make_post("post-3", 100),
        make_post("post-4", 100),
        make_post("post-5", 100),
    ]

    weak_result = calculate_baselines(weak_posts)
    weak_scored = weak_result["groups"][0]["posts"]

    assert weak_scored[0]["scores"]["views"]["flag"] == "unusually_weak"

    # Check unusually strong performance using distinct values.
    strong_posts = [
        make_post("post-1", 10),
        make_post("post-2", 20),
        make_post("post-3", 30),
        make_post("post-4", 40),
        make_post("post-5", 50),
    ]

    strong_result = calculate_baselines(strong_posts)
    strong_scored = strong_result["groups"][0]["posts"]

    assert strong_scored[4]["scores"]["views"]["flag"] == "unusually_strong"


def test_separates_posts_by_topic():
    posts = [
        make_post("edu-1", 100, topic="education"),
        make_post("edu-2", 200, topic="education"),
        make_post("edu-3", 300, topic="education"),
        make_post("sport-1", 100, topic="sports"),
        make_post("sport-2", 200, topic="sports"),
        make_post("sport-3", 300, topic="sports"),
    ]

    result = calculate_baselines(posts)

    assert len(result["groups"]) == 2

    topics = {group["topic"] for group in result["groups"]}
    assert topics == {"education", "sports"}


def test_separates_posts_by_time_bucket():
    posts = [
        make_post("morning-1", 100, published_at="2026-12-10T09:00:00"),
        make_post("morning-2", 200, published_at="2026-12-10T10:00:00"),
        make_post("morning-3", 300, published_at="2026-12-10T11:00:00"),
        make_post("evening-1", 100, published_at="2026-12-10T18:00:00"),
        make_post("evening-2", 200, published_at="2026-12-10T19:00:00"),
        make_post("evening-3", 300, published_at="2026-12-10T20:00:00"),
    ]

    result = calculate_baselines(posts)

    assert len(result["groups"]) == 2

    buckets = {group["time_bucket"] for group in result["groups"]}
    assert buckets == {"morning", "evening"}


def test_returns_insufficient_data_for_small_groups():
    posts = [
        make_post("post-1", 100),
        make_post("post-2", 200),
    ]

    result = calculate_baselines(posts)

    assert result["groups"][0]["status"] == "insufficient_data"
    assert result["groups"][0]["metrics"]["views"]["status"] == "insufficient_data"


def test_returns_insufficient_data_for_missing_metrics():
    posts = [
        make_post("post-1", None),
        make_post("post-2", None),
        make_post("post-3", None),
    ]

    result = calculate_baselines(posts)

    views = result["groups"][0]["metrics"]["views"]

    assert views["status"] == "insufficient_data"
    assert views["sample_size"] == 0


def test_handles_empty_input():
    result = calculate_baselines([])

    assert result["status"] == "insufficient_data"
    assert result["reason"] == "no_posts"
    assert result["groups"] == []


def test_rejects_invalid_minimum_group_size():
    with pytest.raises(ValueError):
        calculate_baselines([], min_group_size=0)

    with pytest.raises(TypeError):
        calculate_baselines([], min_group_size=2.5)


def test_baseline_fixture_matches_hand_calculated_results():
    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "analytics"
        / "baselines_comparable_groups.json"
    )

    with fixture_path.open("r", encoding="utf-8") as file:
        fixture = json.load(file)

    result = calculate_baselines(
        fixture["posts"],
        min_group_size=fixture["minimum_group_size"],
    )

    assert result["status"] == "ok"
    assert len(result["groups"]) == 1

    views = result["groups"][0]["metrics"]["views"]
    expected = fixture["expected_views_baseline"]

    assert views["sample_size"] == expected["sample_size"]
    assert views["mean"] == pytest.approx(expected["mean"])
    assert views["median"] == pytest.approx(expected["median"])
    assert views["std_dev"] == pytest.approx(expected["std_dev"])
    assert views["p25"] == pytest.approx(expected["p25"])
    assert views["p75"] == pytest.approx(expected["p75"])
    assert views["p90"] == pytest.approx(expected["p90"])
