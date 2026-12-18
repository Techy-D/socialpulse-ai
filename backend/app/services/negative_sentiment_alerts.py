"""Workspace-level negative-sentiment alert evaluation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from supabase import Client

from app.services.notifications import create_notification

FEEDBACK_COLUMNS = "id,workspace_id,post_id,source_platform,content,feedback_created_at,collected_at"
SENTIMENT_COLUMNS = "id,feedback_id,sentiment_label,sentiment_score,language,model_name,analyzed_at"


def evaluate_negative_sentiment_alert(
    client: Client,
    workspace_id: str | UUID,
    *,
    threshold: float = 0.5,
    min_sample_size: int = 3,
) -> dict[str, Any]:
    """Evaluate workspace sentiment and notify members when negativity is high."""
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("threshold must be between 0 and 1")
    if min_sample_size < 1:
        raise ValueError("min_sample_size must be at least 1")

    workspace_id = str(workspace_id)

    feedback_response = (
        client.table("feedback")
        .select(FEEDBACK_COLUMNS)
        .eq("workspace_id", workspace_id)
        .execute()
    )
    feedback_rows = feedback_response.data or []

    feedback_ids = [
        str(row["id"])
        for row in feedback_rows
        if isinstance(row, dict) and row.get("id")
    ]

    if not feedback_ids:
        return _empty_result(workspace_id, threshold, min_sample_size)

    sentiment_response = (
        client.table("sentiment_results")
        .select(SENTIMENT_COLUMNS)
        .in_("feedback_id", feedback_ids)
        .execute()
    )
    sentiment_rows = sentiment_response.data or []

    # Keep the latest analysis for each feedback item.
    latest_by_feedback: dict[str, dict[str, Any]] = {}
    for row in sentiment_rows:
        if not isinstance(row, dict) or not row.get("feedback_id"):
            continue

        feedback_id = str(row["feedback_id"])
        previous = latest_by_feedback.get(feedback_id)
        if previous is None or str(row.get("analyzed_at") or "") >= str(
            previous.get("analyzed_at") or ""
        ):
            latest_by_feedback[feedback_id] = row

    analyzed_rows = list(latest_by_feedback.values())
    analyzed_count = len(analyzed_rows)
    negative_count = sum(
        1
        for row in analyzed_rows
        if str(row.get("sentiment_label") or "").lower() == "negative"
    )
    negative_share = (
        negative_count / analyzed_count if analyzed_count else 0.0
    )

    alert_triggered = (
        analyzed_count >= min_sample_size and negative_share >= threshold
    )

    notification_count = 0
    if alert_triggered:
        members_response = (
            client.table("workspace_members")
            .select("user_id")
            .eq("workspace_id", workspace_id)
            .execute()
        )
        member_ids = sorted(
            {
                str(row["user_id"])
                for row in (members_response.data or [])
                if isinstance(row, dict) and row.get("user_id")
            }
        )

        # One notification per member per UTC day, threshold, and workspace.
        day_bucket = datetime.now(UTC).strftime("%Y-%m-%d")
        dedupe_key = (
            f"negative-sentiment:{day_bucket}:{threshold:.4f}:"
            f"{min_sample_size}"
        )

        for user_id in member_ids:
            create_notification(
                client=client,
                workspace_id=workspace_id,
                user_id=user_id,
                type="negative_sentiment_alert",
                title="Negative sentiment spike detected",
                body=(
                    f"{negative_count} of {analyzed_count} analyzed feedback "
                    f"items are negative ({negative_share:.0%}). "
                    f"The configured threshold is {threshold:.0%}."
                ),
                actions=[],
                entity_type="workspace",
                entity_id=workspace_id,
                dedupe_key=dedupe_key,
            )
            notification_count += 1

    return {
        "workspace_id": workspace_id,
        "alert_triggered": alert_triggered,
        "negative_count": negative_count,
        "analyzed_count": analyzed_count,
        "negative_share": round(negative_share, 4),
        "threshold": threshold,
        "min_sample_size": min_sample_size,
        "notification_count": notification_count,
    }


def _empty_result(
    workspace_id: str,
    threshold: float,
    min_sample_size: int,
) -> dict[str, Any]:
    return {
        "workspace_id": workspace_id,
        "alert_triggered": False,
        "negative_count": 0,
        "analyzed_count": 0,
        "negative_share": 0.0,
        "threshold": threshold,
        "min_sample_size": min_sample_size,
        "notification_count": 0,
    }
