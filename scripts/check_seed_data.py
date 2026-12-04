"""Offline validation of generated SocialPulse demo data (no Supabase credentials needed).

Run from the repository root:
    python -m scripts.check_seed_data
"""

from __future__ import annotations

from collections import Counter
from uuid import UUID

from scripts.mock_data import generate_demo_data


def main() -> None:
    owner_id = "00000000-0000-4000-8000-000000000001"
    brand_names = ("Northstar Organics", "UrbanNest Living")
    generated = generate_demo_data(owner_id, brand_names)
    tables = generated["tables"]

    expected = {
        "workspaces": 2,
        "workspace_members": 2,
        "social_accounts": 6,
        "posts": 200,
        "post_metrics": 200,
        "feedback": 2000,
        "sentiment_results": 2000,
        "trends": 12,
        "products": 4,
        "trend_product_matches": 12,
        "drafts": 6,
    }

    for table, count in expected.items():
        actual = len(tables[table])
        if actual != count:
            raise AssertionError(f"{table}: expected {count}, generated {actual}")

    # Validate UUID-shaped IDs and uniqueness within each table.
    for table, rows in tables.items():
        ids = [row["id"] for row in rows if "id" in row]
        for value in ids:
            UUID(value)
        if len(ids) != len(set(ids)):
            raise AssertionError(f"Duplicate primary-key IDs generated in {table}")

    workspaces = {row["id"] for row in tables["workspaces"]}
    accounts = {row["id"]: row["workspace_id"] for row in tables["social_accounts"]}
    posts = {row["id"]: row["social_account_id"] for row in tables["posts"]}
    feedback = {row["id"]: row["post_id"] for row in tables["feedback"]}
    trends = {row["id"]: row["workspace_id"] for row in tables["trends"]}
    products = {row["id"]: row["workspace_id"] for row in tables["products"]}

    for row in tables["workspaces"]:
        assert row["owner_id"] == owner_id
    for row in tables["workspace_members"]:
        assert row["workspace_id"] in workspaces and row["user_id"] == owner_id
    for row in tables["posts"]:
        assert row["social_account_id"] in accounts
    for row in tables["post_metrics"]:
        assert row["post_id"] in posts
    for row in tables["feedback"]:
        assert row["workspace_id"] in workspaces
        assert row["post_id"] in posts
        assert accounts[posts[row["post_id"]]] == row["workspace_id"]
    for row in tables["sentiment_results"]:
        assert row["feedback_id"] in feedback
    for row in tables["trend_product_matches"]:
        assert row["trend_id"] in trends and row["product_id"] in products
        assert trends[row["trend_id"]] == row["workspace_id"]
        assert products[row["product_id"]] == row["workspace_id"]
    for row in tables["drafts"]:
        assert row["workspace_id"] in workspaces
        assert accounts[row["social_account_id"]] == row["workspace_id"]
        assert trends[row["trend_id"]] == row["workspace_id"]
        assert row["created_by"] == owner_id

    languages = Counter(row["language"] for row in tables["sentiment_results"])
    print("OFFLINE SEED DATA CHECK: PASS")
    print("Generated rows:")
    for table, count in expected.items():
        print(f"  {table}: {count}")
    print(f"  sentiment languages: {dict(languages)}")
    print("Primary-key uniqueness: PASS")
    print("Foreign-key/workspace consistency: PASS")
    print("No Supabase connection or API keys were used.")


if __name__ == "__main__":
    main()
