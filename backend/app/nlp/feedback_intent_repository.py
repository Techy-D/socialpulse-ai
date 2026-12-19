"""Supabase access for feedback intent classification and completeness audits."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.db.batch_insert import insert_in_batches
from app.db.supabase_client import get_supabase_client

PAGE_SIZE = 500
INTENT_WRITE_BATCH_SIZE = 100
FEEDBACK_COLUMNS = "id,workspace_id,content"
SENTIMENT_COLUMNS = "id,feedback_id,language,model_name,analyzed_at"
INTENT_COLUMNS = "id,feedback_id,intent_label,model_name,classified_at"


@dataclass(frozen=True)
class FeedbackInventoryBoundary:
    """High-water constraints captured before scanning feedback pages."""

    upper_id: str | None
    upper_collected_at: str | None


class FeedbackIntentRepository:
    """Read and persist intent records through the existing Supabase client."""

    def __init__(self, client: Any | None = None, *, page_size: int = PAGE_SIZE) -> None:
        if page_size < 1:
            raise ValueError("page_size must be at least 1")
        self.client = client if client is not None else get_supabase_client()
        self.page_size = page_size

    def _capture_upper_id(
        self,
        table: str,
        *,
        workspace_id: str | None = None,
    ) -> str | None:
        """Capture the greatest visible ID before scanning a table."""
        query = self.client.table(table).select("id")
        if table == "feedback" and workspace_id is not None:
            query = query.eq("workspace_id", workspace_id)
        response = query.order("id", desc=True).limit(1).execute()
        page = response.data or []
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise RuntimeError(f"Unexpected {table} boundary response")
        if not page:
            return None
        upper_id = page[0].get("id")
        if not isinstance(upper_id, str):
            raise TypeError(f"Missing or invalid ID in {table} boundary response")
        return upper_id

    def capture_feedback_boundary(self) -> FeedbackInventoryBoundary:
        """Capture feedback's ID and collection-time upper bounds before reading pages."""
        response = (
            self.client.table("feedback")
            .select("collected_at")
            .order("collected_at", desc=True)
            .limit(1)
            .execute()
        )
        page = response.data or []
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise RuntimeError("Unexpected feedback time-boundary response")
        collected_at = page[0].get("collected_at") if page else None
        if collected_at is not None and not isinstance(collected_at, str):
            raise RuntimeError("Missing collected_at in feedback time-boundary response")
        upper_id = self._capture_upper_id("feedback")
        if upper_id is None or collected_at is None:
            return FeedbackInventoryBoundary(None, None)
        return FeedbackInventoryBoundary(upper_id, collected_at)

    def _all(
        self,
        table: str,
        columns: str,
        *,
        workspace_id: str | None = None,
        upper_id: str | None = None,
        upper_collected_at: str | None = None,
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """Load stable keyset pages bounded by the table's captured upper ID."""
        if upper_id is None:
            upper_id = self._capture_upper_id(table, workspace_id=workspace_id)
        if upper_id is None:
            return []

        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            query = self.client.table(table).select(columns)
            if table == "feedback" and workspace_id is not None:
                query = query.eq("workspace_id", workspace_id)
            query = query.lte("id", upper_id)
            if table == "feedback" and upper_collected_at is not None:
                query = query.lte("collected_at", upper_collected_at)
            if cursor is not None:
                query = query.gt("id", cursor)
            page_limit = self.page_size
            if max_rows is not None:
                page_limit = min(page_limit, max_rows - len(rows))
            response = query.order("id").limit(page_limit).execute()
            page = response.data or []
            if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                raise RuntimeError(f"Unexpected {table} query response")
            if not page:
                return rows
            page_ids = [row.get("id") for row in page]
            if any(not isinstance(record_id, str) for record_id in page_ids):
                raise RuntimeError(f"Missing ID in {table} page")
            if page_ids != sorted(set(page_ids)):
                raise RuntimeError(f"Unordered or duplicate IDs in {table} page")
            if cursor is not None and page_ids[0] <= cursor:
                raise RuntimeError(f"{table} cursor did not advance")
            if page_ids[-1] > upper_id:
                raise RuntimeError(f"{table} page exceeded its upper ID boundary")
            rows.extend(page)
            if max_rows is not None and len(rows) >= max_rows:
                return rows
            # The server may cap a response below the requested limit. Only an
            # empty page (or the caller's total limit) establishes exhaustion.
            cursor = page_ids[-1]

    def load_feedback(
        self,
        *,
        workspace_id: str | None = None,
        all_workspaces: bool = False,
        boundary: FeedbackInventoryBoundary | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return feedback for exactly one explicitly selected scope."""
        if (workspace_id is not None) == all_workspaces:
            raise ValueError("provide exactly one of workspace_id or all_workspaces=True")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise ValueError("limit must be a positive integer")
        boundary = boundary or self.capture_feedback_boundary()
        if boundary.upper_id is None or boundary.upper_collected_at is None:
            return []
        return self._all(
            "feedback",
            FEEDBACK_COLUMNS,
            workspace_id=workspace_id,
            upper_id=boundary.upper_id,
            upper_collected_at=boundary.upper_collected_at,
            max_rows=limit,
        )

    def load_all_feedback(
        self,
        *,
        boundary: FeedbackInventoryBoundary | None = None,
    ) -> list[dict[str, Any]]:
        """Return the global inventory used to identify true orphan references."""
        boundary = boundary or self.capture_feedback_boundary()
        if boundary.upper_id is None or boundary.upper_collected_at is None:
            return []
        return self._all(
            "feedback",
            FEEDBACK_COLUMNS,
            upper_id=boundary.upper_id,
            upper_collected_at=boundary.upper_collected_at,
        )

    def load_sentiment_results(self) -> list[dict[str, Any]]:
        """Return all sentiment metadata without changing sentiment records."""
        return self._all("sentiment_results", SENTIMENT_COLUMNS)

    def load_intent_results(self) -> list[dict[str, Any]]:
        """Return all stored intent results for skip and verification logic."""
        return self._all("feedback_intent_results", INTENT_COLUMNS)

    def persist_intents(self, records: list[dict[str, Any]]) -> int:
        """Idempotently upsert intent results by their unique feedback ID."""
        if not records:
            return 0
        return insert_in_batches(
            self.client,
            "feedback_intent_results",
            records,
            batch_size=INTENT_WRITE_BATCH_SIZE,
            upsert=True,
        )
