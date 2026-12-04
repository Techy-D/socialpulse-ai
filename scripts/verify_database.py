"""Verify demo seed counts and foreign-key reachability for configured workspaces."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", override=False)

from backend.app.db.supabase_client import get_supabase_client  # noqa: E402
from scripts.mock_data import stable_id  # noqa: E402


def exact_count(client, table: str, filters: list[tuple[str, str]]) -> int:
    # workspace_members has a composite primary key and no id column.
    count_column = "workspace_id" if table == "workspace_members" else "id"
    query = client.table(table).select(count_column, count="exact")
    for column, value in filters:
        query = query.eq(column, value)
    response = query.execute()
    return int(response.count or 0)


def main() -> None:
    owner_id = os.getenv("DEMO_OWNER_USER_ID", "").strip()
    if not owner_id:
        raise RuntimeError("Set DEMO_OWNER_USER_ID in the repository-root .env first.")
    UUID(owner_id)
    client = get_supabase_client()
    brand_names = (
        os.getenv("DEMO_BRAND_ONE_NAME", "Northstar Organics").strip(),
        os.getenv("DEMO_BRAND_TWO_NAME", "UrbanNest Living").strip(),
    )

    expected = {
        "workspace_members": 1,
        "social_accounts": 3,
        "posts": 100,
        "post_metrics": 100,
        "feedback": 1000,
        "sentiment_results": 1000,
        "trends": 6,
        "products": 2,
        "trend_product_matches": 6,
        "drafts": 3,
    }
    failed = False
    print("\nSocialPulse demo database verification")
    for index, brand_name in enumerate(brand_names, start=1):
        workspace_id = stable_id("workspace", f"{owner_id}:brand-{index}")
        members = exact_count(
            client, "workspace_members", [("workspace_id", workspace_id)]
        )
        accounts = (
            client.table("social_accounts")
            .select("id")
            .eq("workspace_id", workspace_id)
            .execute()
            .data
            or []
        )
        account_ids = [r["id"] for r in accounts]
        posts = (
            client.table("posts")
            .select("id")
            .in_("social_account_id", account_ids)
            .execute()
            .data
            or []
            if account_ids
            else []
        )
        post_ids = [r["id"] for r in posts]
        metric_response = (
            client.table("post_metrics")
            .select("id", count="exact")
            .in_("post_id", post_ids)
            .execute()
            if post_ids
            else None
        )
        feedback_count = exact_count(
            client, "feedback", [("workspace_id", workspace_id)]
        )
        feedback_rows = (
            client.table("feedback")
            .select("id")
            .eq("workspace_id", workspace_id)
            .range(0, 999)
            .execute()
            .data
            or []
        )
        feedback_ids = [r["id"] for r in feedback_rows]
        sentiment_count = 0
        for offset in range(0, len(feedback_ids), 100):
            chunk = feedback_ids[offset : offset + 100]
            if chunk:
                response = (
                    client.table("sentiment_results")
                    .select("id", count="exact")
                    .in_("feedback_id", chunk)
                    .execute()
                )
                sentiment_count += int(response.count or 0)

        actual = {
            "workspace_members": members,
            "social_accounts": len(accounts),
            "posts": len(posts),
            "post_metrics": int(metric_response.count or 0) if metric_response else 0,
            "feedback": feedback_count,
            "sentiment_results": sentiment_count,
            "trends": exact_count(client, "trends", [("workspace_id", workspace_id)]),
            "products": exact_count(
                client, "products", [("workspace_id", workspace_id)]
            ),
            "trend_product_matches": exact_count(
                client, "trend_product_matches", [("workspace_id", workspace_id)]
            ),
            "drafts": exact_count(client, "drafts", [("workspace_id", workspace_id)]),
        }
        print(f"\n{brand_name} ({workspace_id})")
        for table, wanted in expected.items():
            ok = actual[table] == wanted
            print(f"  {'PASS' if ok else 'CHECK'} {table}: {actual[table]} / {wanted}")
            failed |= not ok

    if failed:
        raise SystemExit("Verification found count/relationship mismatches.")
    print("\nAll configured demo workspace checks passed.")


if __name__ == "__main__":
    main()
