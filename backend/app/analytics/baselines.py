"""Account-level performance baselines for comparable social media posts."""

from collections.abc import Iterable, Mapping
from datetime import datetime
import math
from typing import Any

import pandas as pd


DEFAULT_MIN_GROUP_SIZE = 3

METRIC_COLUMNS = (
    "views",
    "reach",
    "impressions",
    "likes",
    "comments",
    "shares",
)

GROUP_COLUMNS = (
    "account_id",
    "platform",
    "format",
    "topic",
    "time_bucket",
)


def _clean_label(value: Any) -> str:
    """Return a normalized label."""
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    return value.strip().lower()


def _valid_number(value: Any) -> float | None:
    """Accept finite, non-negative numeric metric values."""
    if isinstance(value, bool):
        return None

    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None

    if not math.isfinite(number) or number < 0:
        return None

    return number


def _get_time_bucket(post: Mapping[str, Any]) -> str:
    """Use an explicit time bucket or derive one from published_at."""

    supplied_bucket = post.get("time_bucket")
    if isinstance(supplied_bucket, str) and supplied_bucket.strip():
        return supplied_bucket.strip().lower()

    published_at = post.get("published_at")

    try:
        if isinstance(published_at, datetime):
            moment = published_at
        elif isinstance(published_at, str):
            moment = datetime.fromisoformat(published_at.strip().replace("Z", "+00:00"))
        else:
            return "unknown"
    except ValueError:
        return "unknown"

    hour = moment.hour

    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "night"


def prepare_posts(posts: Iterable[Mapping[str, Any]]) -> pd.DataFrame:
    """Convert post records into a clean analytics DataFrame."""

    rows = []

    for index, post in enumerate(posts):
        row = {
            "post_id": str(post.get("id") or f"post-{index + 1}"),
            "account_id": _clean_label(post.get("account_id")),
            "platform": _clean_label(post.get("platform")),
            "format": _clean_label(post.get("format") or post.get("post_type")),
            "topic": _clean_label(post.get("topic")),
            "time_bucket": _get_time_bucket(post),
        }

        for metric in METRIC_COLUMNS:
            row[metric] = _valid_number(post.get(metric))

        rows.append(row)

    return pd.DataFrame(rows)


def _classify_performance(percentile: float, z_score: float) -> str:
    """Flag unusually strong or weak performance."""

    if percentile >= 90 or z_score >= 2:
        return "unusually_strong"

    if percentile <= 10 or z_score <= -2:
        return "unusually_weak"

    return "typical"


def calculate_baselines(
    posts: Iterable[Mapping[str, Any]],
    *,
    min_group_size: int = DEFAULT_MIN_GROUP_SIZE,
) -> dict[str, Any]:
    """Calculate baselines and individual post scores.

    Posts are compared only within the same account, platform, format,
    topic and time bucket.
    """

    if isinstance(min_group_size, bool) or not isinstance(min_group_size, int):
        raise TypeError("min_group_size must be an integer")

    if min_group_size < 1:
        raise ValueError("min_group_size must be at least 1")

    df = prepare_posts(posts)

    if df.empty:
        return {
            "status": "insufficient_data",
            "reason": "no_posts",
            "minimum_group_size": min_group_size,
            "groups": [],
        }

    groups = []

    for keys, group in df.groupby(
        list(GROUP_COLUMNS),
        dropna=False,
        sort=True,
    ):
        group_values = dict(zip(GROUP_COLUMNS, keys))

        group_result = {
            **group_values,
            "sample_size": len(group),
            "status": ("ok" if len(group) >= min_group_size else "insufficient_data"),
            "metrics": {},
            "posts": [],
        }

        post_scores = {index: {} for index in group.index}

        for metric in METRIC_COLUMNS:
            values = group[metric].dropna()

            if len(values) < min_group_size:
                group_result["metrics"][metric] = {
                    "status": "insufficient_data",
                    "sample_size": len(values),
                }

                for index in group.index:
                    post_scores[index][metric] = {
                        "status": "insufficient_data",
                        "flag": "not_scored",
                    }

                continue

            mean = float(values.mean())
            median = float(values.median())
            std_dev = float(values.std(ddof=0))

            stats = {
                "status": "ok",
                "sample_size": int(len(values)),
                "mean": mean,
                "median": median,
                "std_dev": std_dev,
                "p25": float(values.quantile(0.25)),
                "p75": float(values.quantile(0.75)),
                "p90": float(values.quantile(0.90)),
            }

            group_result["metrics"][metric] = stats

            percentile_ranks = values.rank(pct=True) * 100

            for index, value in values.items():
                percentile = float(percentile_ranks.loc[index])

                z_score = (float(value) - mean) / std_dev if std_dev > 0 else 0.0

                flag = _classify_performance(percentile, z_score)

                post_scores[index][metric] = {
                    "status": "ok",
                    "value": float(value),
                    "percentile": round(percentile, 2),
                    "z_score": round(z_score, 2),
                    "flag": flag,
                }

            for index in group.index:
                if metric not in post_scores[index]:
                    post_scores[index][metric] = {
                        "status": "insufficient_data",
                        "flag": "not_scored",
                    }

        for index, row in group.iterrows():
            group_result["posts"].append(
                {
                    "post_id": row["post_id"],
                    "scores": post_scores[index],
                }
            )

        groups.append(group_result)

    return {
        "status": "ok",
        "reason": None,
        "minimum_group_size": min_group_size,
        "groups": groups,
    }
