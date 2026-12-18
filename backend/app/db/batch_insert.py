from typing import Any

from supabase import Client

from .db_errors import classify_database_error


class BatchInsertError(RuntimeError):
    """Raised with table and batch context when a Supabase batch fails."""

    def __init__(self, table_name: str, batch_number: int, error_info: dict[str, Any]):
        self.table_name = table_name
        self.batch_number = batch_number
        self.error_info = error_info
        super().__init__(
            f"{table_name}: batch {batch_number} failed "
            f"({error_info['type']}, code={error_info['code']}): "
            f"{error_info['description']} Details: {error_info['message']}"
        )


CONFLICT_COLUMNS = {
    "workspace_members": "workspace_id,user_id",
    "social_accounts": "workspace_id,platform,platform_account_id",
    "post_metrics": "post_id,recorded_at",
    "trend_product_matches": "workspace_id,trend_id,product_id",
    "feedback_intent_results": "feedback_id",
}


def get_conflict_columns(table_name: str) -> str:
    """Use documented composite unique constraints; otherwise use the table's id PK."""
    return CONFLICT_COLUMNS.get(table_name, "id")


def insert_in_batches(
    client: Client,
    table_name: str,
    records: list[dict[str, Any]],
    batch_size: int = 100,
    upsert: bool = True,
) -> int:
    """Insert/upsert records in bounded batches; deterministic IDs make reruns safe."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")
    if not records:
        return 0

    total = 0
    for offset in range(0, len(records), batch_size):
        batch_number = offset // batch_size + 1
        batch = records[offset : offset + batch_size]
        try:
            query = client.table(table_name)
            response = (
                query.upsert(batch, on_conflict=get_conflict_columns(table_name)).execute()
                if upsert
                else query.insert(batch).execute()
            )
            total += len(response.data or [])
        except Exception as exc:
            raise BatchInsertError(table_name, batch_number, classify_database_error(exc)) from exc
    return total
