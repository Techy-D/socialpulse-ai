"""Offline checks for the per-workspace filtering performed by seed_data.py.

Run from the repository root with:
    python -m unittest scripts.test_seed_data_scoping

This test calls the loader's in-memory scoping helper and never connects to Supabase.
"""

from __future__ import annotations

import unittest

from scripts.mock_data import generate_demo_data
from scripts.seed_data import scope_workspace_data


def row_keys(table: str, rows: list[dict]) -> set[tuple]:
    """Return comparable identities, including the membership composite key."""
    if table == "workspace_members":
        return {(row["workspace_id"], row["user_id"], row["role"]) for row in rows}
    return {(row["id"],) for row in rows}


class WorkspaceScopingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.owner_id = "00000000-0000-4000-8000-000000000001"
        cls.generated = generate_demo_data(
            cls.owner_id, ("Northstar Organics", "UrbanNest Living")
        )
        cls.tables = cls.generated["tables"]
        cls.workspace_ids = cls.generated["workspace_ids"]
        cls.scoped = {
            workspace_id: scope_workspace_data(cls.tables, workspace_id)
            for workspace_id in cls.workspace_ids
        }

    def test_each_workspace_contains_only_its_records(self) -> None:
        tables_with_ids = (
            "workspaces",
            "workspace_members",
            "social_accounts",
            "posts",
            "post_metrics",
            "feedback",
            "sentiment_results",
            "trends",
            "products",
            "trend_product_matches",
            "drafts",
        )
        account_workspace = {
            row["id"]: row["workspace_id"] for row in self.tables["social_accounts"]
        }
        post_workspace = {
            row["id"]: account_workspace[row["social_account_id"]]
            for row in self.tables["posts"]
        }
        feedback_workspace = {
            row["id"]: row["workspace_id"] for row in self.tables["feedback"]
        }
        expected_by_table = {
            "workspaces": lambda wid: [r for r in self.tables["workspaces"] if r["id"] == wid],
            "workspace_members": lambda wid: [r for r in self.tables["workspace_members"] if r["workspace_id"] == wid],
            "social_accounts": lambda wid: [r for r in self.tables["social_accounts"] if r["workspace_id"] == wid],
            "posts": lambda wid: [r for r in self.tables["posts"] if account_workspace[r["social_account_id"]] == wid],
            "post_metrics": lambda wid: [r for r in self.tables["post_metrics"] if post_workspace[r["post_id"]] == wid],
            "feedback": lambda wid: [r for r in self.tables["feedback"] if r["workspace_id"] == wid],
            "sentiment_results": lambda wid: [r for r in self.tables["sentiment_results"] if feedback_workspace[r["feedback_id"]] == wid],
            "trends": lambda wid: [r for r in self.tables["trends"] if r["workspace_id"] == wid],
            "products": lambda wid: [r for r in self.tables["products"] if r["workspace_id"] == wid],
            "trend_product_matches": lambda wid: [r for r in self.tables["trend_product_matches"] if r["workspace_id"] == wid],
            "drafts": lambda wid: [r for r in self.tables["drafts"] if r["workspace_id"] == wid],
        }

        for workspace_id in self.workspace_ids:
            with self.subTest(workspace_id=workspace_id):
                scoped = self.scoped[workspace_id]
                self.assertEqual(len(scoped["posts"]), 100)
                self.assertEqual(len(scoped["post_metrics"]), 100)
                for table in tables_with_ids:
                    with self.subTest(table=table):
                        expected = row_keys(table, expected_by_table[table](workspace_id))
                        actual = row_keys(table, scoped[table])
                        if actual != expected:
                            self.fail(
                                f"{table} crossed workspace scope: "
                                f"{len(actual - expected)} unexpected and "
                                f"{len(expected - actual)} missing records"
                            )

    def test_child_rows_follow_workspace_parent_ids(self) -> None:
        for workspace_id in self.workspace_ids:
            with self.subTest(workspace_id=workspace_id):
                scoped = self.scoped[workspace_id]
                account_ids = {row["id"] for row in scoped["social_accounts"]}
                post_ids = {row["id"] for row in scoped["posts"]}
                feedback_ids = {row["id"] for row in scoped["feedback"]}
                trend_ids = {row["id"] for row in scoped["trends"]}
                product_ids = {row["id"] for row in scoped["products"]}

                self.assertTrue(all(r["social_account_id"] in account_ids for r in scoped["posts"]))
                self.assertTrue(all(r["post_id"] in post_ids for r in scoped["post_metrics"]))
                self.assertTrue(all(r["feedback_id"] in feedback_ids for r in scoped["sentiment_results"]))
                self.assertTrue(all(r["trend_id"] in trend_ids and r["product_id"] in product_ids for r in scoped["trend_product_matches"]))

    def test_two_scoped_datasets_do_not_overlap(self) -> None:
        first_id, second_id = self.workspace_ids
        for table in self.tables:
            with self.subTest(table=table):
                first_rows = row_keys(table, self.scoped[first_id][table])
                second_rows = row_keys(table, self.scoped[second_id][table])
                self.assertTrue(
                    first_rows.isdisjoint(second_rows),
                    f"{table} contains records from both workspaces",
                )


if __name__ == "__main__":
    unittest.main()
