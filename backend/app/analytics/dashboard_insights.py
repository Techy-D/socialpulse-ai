
"""Additional dashboard insights using existing metric calculations."""

from datetime import tzinfo
from typing import Any

from app.analytics.dashboard_overview import build_post_metrics


def _value(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from an object or dictionary."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def build_dashboard_insights(
    rows: list[dict],
    tz: tzinfo,
    feedback_rows: list[dict] | None = None,
    sentiment_rows: list[dict] | None = None,
) -> dict:
    """Build ranked posts, format/account comparisons and sentiment summary."""

    feedback_rows = feedback_rows or []
    sentiment_rows = sentiment_rows or []

    # Keep one metadata record per post.
    metadata = {}
    for row in rows:
        post_id = row.get("id")
        if post_id is not None:
            metadata.setdefault(str(post_id), row)


    # Calculate metrics separately for each post.
    # This preserves the original post ID while merging duplicate snapshots.
    rows_by_id = {}

    for row in rows:
        post_id = row.get("id")
        if post_id is not None:
            rows_by_id.setdefault(str(post_id), []).append(row)

    ranked = []

    for post_id, post_rows in rows_by_id.items():
        calculated = build_post_metrics(post_rows, tz=tz)

        if not calculated:
            continue

        post = calculated[0]
        snapshot = _value(post, "snapshot")
        engagement = _value(post, "engagement")

        if snapshot is None or engagement is None:
            continue

        source = post_rows[0]
        rate = _value(engagement, "rate")

        if rate is None:
            continue

        ranked.append({
            "post_id": post_id,
            "account_id": source.get("social_account_id"),
            "platform": _value(post, "platform"),
            "post_type": source.get("post_type"),
            "published_at": source.get("published_at"),
            "engagement_rate": round(float(rate), 2),
            "denominator_source": _value(
                engagement, "denominator_source"
            ),
            "views": _value(snapshot, "views"),
            "reach": _value(snapshot, "reach"),
            "impressions": _value(snapshot, "impressions"),
            "likes": _value(snapshot, "likes"),
            "comments": _value(snapshot, "comments"),
            "shares": _value(snapshot, "shares"),
        })

    ranked.sort(
        key=lambda item: (
            -item["engagement_rate"],
            item["post_id"],
        )
    )


    def summarize(group_rows, group_ranked):
        rates = [item["engagement_rate"] for item in group_ranked]
        return {
            "published_posts": len(group_rows),
            "analyzed_posts": len(rates),
            "average_engagement_rate": (
                round(sum(rates) / len(rates), 2) if rates else None
            ),
        }

    # Count published posts by format and account.
    published_rows = []
    seen_ids = set()

    for row in rows:
        post_id = str(row.get("id", ""))
        if not post_id or post_id in seen_ids:
            continue
        seen_ids.add(post_id)

        if str(row.get("status", "")).lower() == "published":
            published_rows.append(row)

    format_comparison = {}
    format_names = {
        str(row.get("post_type") or "").strip().lower()
        for row in published_rows
        if str(row.get("post_type") or "").strip()
    }

    for name in sorted(format_names):
        group_rows = [
            row for row in published_rows
            if str(row.get("post_type") or "").strip().lower() == name
        ]
        group_ids = {str(row["id"]) for row in group_rows}
        group_ranked = [
            item for item in ranked
            if item["post_id"] in group_ids
        ]
        format_comparison[name] = summarize(
            group_rows, group_ranked
        )

    account_breakdown = {}
    account_ids = {
        str(row.get("social_account_id"))
        for row in published_rows
        if row.get("social_account_id") is not None
    }

    for account_id in sorted(account_ids):
        group_rows = [
            row for row in published_rows
            if str(row.get("social_account_id")) == account_id
        ]
        group_ids = {str(row["id"]) for row in group_rows}
        group_ranked = [
            item for item in ranked
            if item["post_id"] in group_ids
        ]
        account_breakdown[account_id] = summarize(
            group_rows, group_ranked
        )

    # Use the latest available sentiment result per feedback item.
    latest_sentiment = {}
    for item in sentiment_rows:
        feedback_id = item.get("feedback_id")
        if feedback_id is None:
            continue

        key = str(feedback_id)
        timestamp = str(item.get("analyzed_at") or "")
        previous = latest_sentiment.get(key)

        if previous is None or timestamp >= str(
            previous.get("analyzed_at") or ""
        ):
            latest_sentiment[key] = item

    feedback_ids = {
        str(row["id"])
        for row in feedback_rows
        if row.get("id") is not None
    }

    counts = {}
    scores = {}

    for feedback_id, item in latest_sentiment.items():
        if feedback_id not in feedback_ids:
            continue

        label = str(item.get("sentiment_label") or "unknown").lower()
        counts[label] = counts.get(label, 0) + 1

        score = item.get("sentiment_score")
        if score is not None:
            scores.setdefault(label, []).append(float(score))

    average_scores = {
        label: round(sum(values) / len(values), 4)
        for label, values in sorted(scores.items())
        if values
    }

    return {
        "top_posts": ranked[:5],
        "bottom_posts": sorted(
            ranked,
            key=lambda item: (
                item["engagement_rate"],
                item["post_id"] or "",
            ),
        )[:5],
        "format_comparison": format_comparison,
        "account_breakdown": account_breakdown,
        "sentiment": {
            "analyzed_feedback": sum(counts.values()),
            "counts": dict(sorted(counts.items())),
            "average_scores": average_scores,
        },
    }
