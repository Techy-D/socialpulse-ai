"""Rule-based diagnosis for an individual social media post."""

from typing import Any

from app.analytics.baselines import (
    GROUP_COLUMNS,
    METRIC_COLUMNS,
    _valid_number,
    calculate_baselines,
)
from app.analytics.posting_time_analysis import select_latest_snapshot


def _flatten_post(post: dict[str, Any]) -> dict[str, Any]:
    """Normalize a database post and its latest metric snapshot."""

    snapshot = select_latest_snapshot(post.get("post_metrics", []))

    result = {
        **post,
        "account_id": post.get("social_account_id", post.get("account_id")),
        "format": post.get("post_type", post.get("format")),
        "topic": post.get("topic") or "unknown",
    }

    if snapshot is not None:
        for metric in METRIC_COLUMNS:
            result[metric] = (
                snapshot.get(metric)
                if isinstance(snapshot, dict)
                else getattr(snapshot, metric, None)
            )

    return result


def _group_matches(
    post: dict[str, Any],
    group: dict[str, Any],
) -> bool:
    """Check whether a post belongs to a comparable group."""

    for key in GROUP_COLUMNS:
        post_value = post.get(key)
        if key == "format":
            post_value = post_value or post.get("post_type")

        normalized = str(post_value or "unknown").strip().lower()

        if normalized != group[key]:
            return False

    return True


def diagnose_post(
    post: dict[str, Any],
    comparable_posts: list[dict[str, Any]],
    *,
    min_group_size: int = 3,
) -> dict[str, Any]:
    """Compare a post against independent comparable posts."""

    target = _flatten_post(post)

    peers = [
        _flatten_post(item)
        for item in comparable_posts
        if str(item.get("id")) != str(post.get("id"))
    ]

    observed_performance = {metric: _valid_number(target.get(metric)) for metric in METRIC_COLUMNS}

    baseline = calculate_baselines(
        peers,
        min_group_size=min_group_size,
    )

    matching_group = next(
        (group for group in baseline["groups"] if _group_matches(target, group)),
        None,
    )

    if matching_group is None:
        return _insufficient_result(observed_performance, len(peers))

    peer_group = [item for item in peers if _group_matches(item, matching_group)]

    benchmark_metrics = {}
    evidence = []
    explaining_factors = []
    corrective_actions = []

    for metric in METRIC_COLUMNS:
        values = [
            value for item in peer_group if (value := _valid_number(item.get(metric))) is not None
        ]

        stats = matching_group["metrics"].get(metric, {})

        benchmark_metrics[metric] = {
            "status": stats.get("status", "insufficient_data"),
            "mean": stats.get("mean"),
            "median": stats.get("median"),
            "sample_size": stats.get("sample_size", 0),
        }

        target_value = observed_performance[metric]

        if len(values) < min_group_size or target_value is None:
            continue

        mean = sum(values) / len(values)
        variance = sum((value - mean) ** 2 for value in values) / len(values)
        std_dev = variance**0.5

        percentile = (
            (
                sum(value < target_value for value in values)
                + 0.5 * sum(value == target_value for value in values)
            )
            / len(values)
            * 100
        )

        z_score = (target_value - mean) / std_dev if std_dev > 0 else 0.0

        flag = (
            "unusually_strong"
            if percentile >= 90 or z_score >= 2
            else "unusually_weak"
            if percentile <= 10 or z_score <= -2
            else "typical"
        )

        evidence.append(
            {
                "metric": metric,
                "observed_value": target_value,
                "percentile": round(percentile, 2),
                "z_score": round(z_score, 2),
                "comparison_sample_size": len(values),
                "performance_flag": flag,
            }
        )

        if flag == "unusually_weak":
            explaining_factors.append(
                f"{metric} is below the comparable-group range. "
                "This association does not establish a cause."
            )
            corrective_actions.append(
                f"Review {metric} and test a relevant content or distribution improvement."
            )

        elif flag == "unusually_strong":
            explaining_factors.append(f"{metric} is unusually strong compared with similar posts.")
            corrective_actions.append(
                f"Study which content characteristics may be associated with stronger {metric}."
            )

    sample_size = matching_group["sample_size"]

    if not corrective_actions:
        corrective_actions.append("Continue monitoring performance against comparable posts.")

    scored_metrics = len(evidence)

    confidence = (
        "high"
        if sample_size >= 10 and scored_metrics >= 3
        else "moderate"
        if sample_size >= min_group_size and scored_metrics > 0
        else "low"
    )

    return {
        "observed_performance": observed_performance,
        "benchmark": {
            "status": matching_group["status"],
            "sample_size": sample_size,
            "comparison_group": {key: matching_group[key] for key in GROUP_COLUMNS},
            "metrics": benchmark_metrics,
        },
        "explaining_factors": explaining_factors,
        "evidence": evidence,
        "corrective_actions": corrective_actions,
        "confidence_indicator": confidence,
    }


def _insufficient_result(
    observed_performance: dict[str, Any],
    sample_size: int,
) -> dict[str, Any]:
    """Return a safe diagnosis when comparable data is unavailable."""

    return {
        "observed_performance": observed_performance,
        "benchmark": {
            "status": "insufficient_data",
            "sample_size": sample_size,
        },
        "explaining_factors": [],
        "evidence": [],
        "corrective_actions": [
            "Collect more comparable post-performance data before making changes."
        ],
        "confidence_indicator": "low",
    }
