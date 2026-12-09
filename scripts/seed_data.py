"""One-command SocialPulse demo workspace loader.

Run from the repository root:
    python -m scripts.seed_data
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", override=False)

from backend.app.db.safe_reload import safe_reload_workspace  # noqa: E402
from backend.app.db.supabase_client import get_supabase_client  # noqa: E402
from scripts.mock_data import generate_demo_data  # noqa: E402


def scope_workspace_data(
    tables: dict[str, list[dict]], workspace_id: str
) -> dict[str, list[dict]]:
    """Return only the generated records belonging to one workspace."""
    scoped = {
        table: [
            row
            for row in rows
            if (
                row.get("workspace_id") == workspace_id
                or (table == "workspaces" and row.get("id") == workspace_id)
                or table in {"posts", "post_metrics", "sentiment_results"}
            )
        ]
        for table, rows in tables.items()
    }

    # Child tables without workspace_id are filtered through their parent IDs.
    account_ids = {row["id"] for row in scoped["social_accounts"]}
    scoped["posts"] = [
        row for row in tables["posts"] if row["social_account_id"] in account_ids
    ]
    post_ids = {row["id"] for row in scoped["posts"]}
    feedback_ids = {row["id"] for row in scoped["feedback"]}
    trend_ids = {row["id"] for row in scoped["trends"]}
    product_ids = {row["id"] for row in scoped["products"]}

    scoped["post_metrics"] = [
        row for row in tables["post_metrics"] if row["post_id"] in post_ids
    ]
    scoped["sentiment_results"] = [
        row for row in tables["sentiment_results"] if row["feedback_id"] in feedback_ids
    ]
    scoped["trend_product_matches"] = [
        row
        for row in tables["trend_product_matches"]
        if row["trend_id"] in trend_ids and row["product_id"] in product_ids
    ]
    scoped["drafts"] = [
        row for row in tables["drafts"] if row["workspace_id"] == workspace_id
    ]
    return scoped


def main() -> None:
    from backend.app.db.safe_reload import safe_reload_workspace
    from backend.app.db.supabase_client import get_supabase_client

    owner_id = os.getenv("DEMO_OWNER_USER_ID", "").strip()
    if not owner_id:
        raise RuntimeError(
            "Set DEMO_OWNER_USER_ID in .env to an existing public.users.id. "
            "The loader will not invent or create an authenticated user."
        )
    try:
        UUID(owner_id)
    except ValueError as exc:
        raise RuntimeError("DEMO_OWNER_USER_ID must be a valid UUID.") from exc

    brand_names = (
        os.getenv("DEMO_BRAND_ONE_NAME", "Northstar Organics").strip(),
        os.getenv("DEMO_BRAND_TWO_NAME", "UrbanNest Living").strip(),
    )
    if not all(brand_names) or brand_names[0].casefold() == brand_names[1].casefold():
        raise RuntimeError("Provide two non-empty, different demo brand names.")

    client = get_supabase_client()
    user = client.table("users").select("id").eq("id", owner_id).limit(1).execute()
    if not user.data:
        raise RuntimeError(
            "DEMO_OWNER_USER_ID was not found in public.users. Ask the team to create/"
            "confirm the demo user before loading."
        )

    generated = generate_demo_data(owner_id, brand_names)
    totals: dict[str, int] = {}
    for workspace_id in generated["workspace_ids"]:
        scoped = scope_workspace_data(generated["tables"], workspace_id)

        result = safe_reload_workspace(client, workspace_id, scoped, batch_size=100)
        for table, count in result.items():
            totals[table] = totals.get(table, 0) + count

    print("\nSocialPulse demo data loaded successfully.")
    print(f"Workspaces (demo brands): {len(generated['workspace_ids'])}")
    print(f"Social accounts: {totals.get('social_accounts', 0)}")
    print(f"Posts: {totals.get('posts', 0)}")
    print(f"Feedback/comments: {totals.get('feedback', 0)}")
    print(f"Sentiment results: {totals.get('sentiment_results', 0)}")
    print("Safe to rerun: deterministic IDs + upsert; no existing rows were deleted.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nSEED FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
