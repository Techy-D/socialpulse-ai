from datetime import UTC, datetime
from typing import Any

from app.adapters.base import PlatformAdapter
from app.adapters.publication import is_verified_youtube_publication
from app.analytics.metric_snapshot import build_metric_snapshot, legacy_metric_columns
from app.analytics.normalizer import normalize_metrics


def upsert_ingested_posts(client: Any, rows: list[dict[str, Any]]) -> None:
    """Keep omitted status out of unverified upserts, including mixed batches."""
    for verified in (False, True):
        batch = [row for row in rows if ("status" in row) == verified]
        if batch:
            client.table("posts").upsert(
                batch, on_conflict="social_account_id,platform_post_id"
            ).execute()


async def ingest_account(
    client: Any,
    adapter: PlatformAdapter,
    social_account_id: str,
    access_token: str,
    *,
    limit: int = 25,
    since: datetime | None = None,
) -> dict[str, int]:
    if not social_account_id.strip():
        raise ValueError("social_account_id cannot be empty")

    if not access_token:
        raise ValueError("access_token cannot be empty")

    platform = adapter.platform.lower()

    posts = list(
        await adapter.fetch_posts(
            access_token,
            limit=limit,
            since=since,
        )
    )

    post_rows = {}
    for post in posts:
        post_id = post.get("id")
        if not isinstance(post_id, str) or not post_id.strip():
            continue

        title = post.get("title")
        description = post.get("description")

        content = "\n\n".join(
            value for value in (title, description) if isinstance(value, str) and value
        )

        post_rows[post_id] = {
            "social_account_id": social_account_id,
            "platform_post_id": post_id,
            "content": content,
            "post_type": "video" if platform == "youtube" else "post",
            "published_at": post.get("published_at"),
        }
        if is_verified_youtube_publication(platform, post):
            post_rows[post_id]["status"] = "published"

    post_rows = list(post_rows.values())
    platform_ids = [row["platform_post_id"] for row in post_rows]

    raw_metrics = await adapter.fetch_metrics(
        access_token,
        platform_ids,
    )

    upsert_ingested_posts(client, post_rows)

    post_ids = {}
    if platform_ids:
        result = (
            client.table("posts")
            .select("id,platform_post_id")
            .eq("social_account_id", social_account_id)
            .in_("platform_post_id", platform_ids)
            .execute()
        )

        post_ids = {str(row["platform_post_id"]): str(row["id"]) for row in (result.data or [])}

    recorded_at = datetime.now(UTC).isoformat()
    metric_rows = []

    for platform_id, values in raw_metrics.items():
        database_id = post_ids.get(platform_id)

        if database_id is None or not isinstance(values, dict):
            continue

        normalized = normalize_metrics(
            platform,
            platform_id,
            values,
        ).to_dict()
        snapshot = build_metric_snapshot(normalized)

        metric_rows.append(
            {
                "post_id": database_id,
                **legacy_metric_columns(snapshot),
                "recorded_at": recorded_at,
                "metric_snapshot": snapshot,
            }
        )

    if metric_rows:
        (
            client.table("post_metrics")
            .upsert(
                metric_rows,
                on_conflict="post_id,recorded_at",
            )
            .execute()
        )

    return {
        "posts": len(post_rows),
        "metrics": len(metric_rows),
    }
