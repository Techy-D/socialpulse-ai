from typing import Any

from backend.app.db.db_errors import classify_database_error
from supabase import Client


class BatchInsertError(Exception):
    """Raised when a database batch insertion fails."""

    def __init__(
        self,
        table_name: str,
        batch_number: int,
        error_info: dict[str, Any],
    ):
        self.table_name = table_name
        self.batch_number = batch_number
        self.error_info = error_info

        super().__init__(
            f"Batch {batch_number} failed for table "
            f"'{table_name}': {error_info['type']} - "
            f"{error_info['description']}"
        )


def get_conflict_columns(table_name: str) -> str:
    """
    Return unique columns used to identify duplicate records.
    """

    conflict_columns = {
        "workspace_members": "workspace_id,user_id",
        "post_metrics": "post_id,recorded_at",
        "social_accounts": "workspace_id,platform,platform_account_id",
        "trend_product_matches": "workspace_id,trend_id,product_id",
    }

    if table_name not in conflict_columns:
        raise ValueError(f"No approved conflict columns configured for '{table_name}'.")

    return conflict_columns[table_name]


def insert_in_batches(
    client: Client,
    table_name: str,
    records: list[dict[str, Any]],
    batch_size: int = 100,
    upsert: bool = False,
) -> int:
    """
    Insert records into a Supabase table in smaller batches.

    If upsert=True, existing records are updated using their
    configured unique conflict columns.

    Returns the number of records returned by Supabase.
    """

    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero.")

    if not records:
        return 0

    total_inserted = 0

    for start in range(0, len(records), batch_size):
        batch = records[start : start + batch_size]
        batch_number = (start // batch_size) + 1

        try:
            table = client.table(table_name)

            if upsert:
                conflict_columns = get_conflict_columns(table_name)

                response = table.upsert(
                    batch,
                    on_conflict=conflict_columns,
                ).execute()
            else:
                response = table.insert(batch).execute()

            inserted_records = response.data or []
            total_inserted += len(inserted_records)

        except Exception as error:
            error_info = classify_database_error(error)

            raise BatchInsertError(
                table_name=table_name,
                batch_number=batch_number,
                error_info=error_info,
            ) from error

    return total_inserted
