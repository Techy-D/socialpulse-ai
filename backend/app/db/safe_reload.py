from typing import Any

from supabase import Client

from backend.app.db.batch_insert import insert_in_batches


# This order follows the foreign keys documented in docs/database-mapping.md.
WORKSPACE_LOAD_ORDER = [
    "workspaces",
    "workspace_members",
    "social_accounts",
    "trends",
    "products",
    "posts",
    "post_metrics",
    "feedback",
    "sentiment_results",
    "trend_product_matches",
    "drafts",
]


def _validate_scope(workspace_id: str, tables: dict[str, list[dict[str, Any]]]) -> None:
    """Reject records that can be proven to belong to a different workspace."""
    for table_name, records in tables.items():
        for record in records:
            if table_name == "workspaces":
                actual = record.get("id")
            elif "workspace_id" in record:
                actual = record.get("workspace_id")
            else:
                # Child rows without workspace_id are checked through their parent IDs below.
                continue
            if actual != workspace_id:
                raise ValueError(
                    f"Refusing to reload '{table_name}': record is outside workspace {workspace_id}."
                )

    account_ids = {r["id"] for r in tables.get("social_accounts", [])}
    post_ids = {r["id"] for r in tables.get("posts", [])}
    feedback_ids = {r["id"] for r in tables.get("feedback", [])}
    trend_ids = {r["id"] for r in tables.get("trends", [])}
    product_ids = {r["id"] for r in tables.get("products", [])}

    for row in tables.get("posts", []):
        if account_ids and row.get("social_account_id") not in account_ids:
            raise ValueError("A post references a social account outside this seed workspace.")
    for row in tables.get("post_metrics", []):
        if post_ids and row.get("post_id") not in post_ids:
            raise ValueError("A post metric references a post outside this seed workspace.")
    for row in tables.get("sentiment_results", []):
        if feedback_ids and row.get("feedback_id") not in feedback_ids:
            raise ValueError("A sentiment result references feedback outside this seed workspace.")
    for row in tables.get("trend_product_matches", []):
        if row.get("trend_id") not in trend_ids or row.get("product_id") not in product_ids:
            raise ValueError("A trend-product match crosses workspace boundaries.")


def safe_reload_workspace(
    client: Client,
    workspace_id: str,
    workspace_data: dict[str, list[dict[str, Any]]],
    batch_size: int = 100,
) -> dict[str, int]:
    """
    Idempotently upsert only the supplied workspace's demo records.
    No DELETE/TRUNCATE is performed; a failed run can safely be repeated.
    """
    if not workspace_id.strip():
        raise ValueError("workspace_id cannot be empty.")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")

    unknown = set(workspace_data) - set(WORKSPACE_LOAD_ORDER)
    if unknown:
        raise ValueError(f"Unsupported tables in workspace reload: {sorted(unknown)}")

    _validate_scope(workspace_id, workspace_data)
    results: dict[str, int] = {}
    for table_name in WORKSPACE_LOAD_ORDER:
        records = workspace_data.get(table_name, [])
        if records:
            results[table_name] = insert_in_batches(
                client, table_name, records, batch_size=batch_size, upsert=True
            )
    return results
