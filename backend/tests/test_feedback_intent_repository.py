from types import SimpleNamespace

import pytest

from app.db.batch_insert import get_conflict_columns
from app.nlp.feedback_intent_repository import (
    FeedbackIntentRepository,
    FeedbackInventoryBoundary,
)


class Query:
    def __init__(self, source, server_cap=None):
        self.source = source
        self.server_cap = server_cap
        self.filters = []
        self.order_field = "id"
        self.descending = False
        self.page_limit = None

    def select(self, _columns):
        return self

    def order(self, field, desc=False):
        self.order_field = field
        self.descending = desc
        return self

    def eq(self, field, value):
        self.filters.append(("eq", field, value))
        return self

    def gt(self, field, value):
        self.filters.append(("gt", field, value))
        return self

    def lte(self, field, value):
        self.filters.append(("lte", field, value))
        return self

    def limit(self, size):
        self.page_limit = size
        return self

    def execute(self):
        rows = list(self.source)
        for operator, field, value in self.filters:
            if operator == "eq":
                rows = [row for row in rows if row.get(field) == value]
            elif operator == "gt":
                rows = [row for row in rows if row.get(field) > value]
            else:
                rows = [row for row in rows if row.get(field) <= value]
        rows.sort(key=lambda row: row.get(self.order_field), reverse=self.descending)
        if self.page_limit is not None:
            rows = rows[: self.page_limit]
        if self.server_cap is not None:
            rows = rows[: self.server_cap]
        return SimpleNamespace(data=rows)


class FakeClient:
    def __init__(self, rows, *, server_cap=None):
        self.tables = {"feedback": rows}
        self.queries = []
        self.server_cap = server_cap

    def table(self, name):
        query = Query(self.tables.get(name, []), self.server_cap)
        self.queries.append((name, query))
        return query


def make_rows(count=7):
    return [
        {
            "id": f"00000000-0000-0000-0000-{index:012d}",
            "workspace_id": "workspace-1" if index < 6 else "workspace-2",
            "content": f"feedback-{index}",
            "collected_at": f"2026-01-01T00:00:{index:02d}+00:00",
        }
        for index in range(1, count + 1)
    ]


def test_repository_paginates_with_cursor_and_workspace_filter():
    client = FakeClient(make_rows())
    repo = FeedbackIntentRepository(client, page_size=2)
    boundary = repo.capture_feedback_boundary()
    rows = repo.load_feedback(
        workspace_id="workspace-1",
        boundary=boundary,
    )

    assert [row["content"] for row in rows] == [f"feedback-{i}" for i in range(1, 6)]
    page_queries = [query for name, query in client.queries if name == "feedback"][-4:]
    assert [
        next((value for operator, field, value in query.filters if operator == "gt"), None)
        for query in page_queries
    ] == [None, rows[1]["id"], rows[3]["id"], rows[4]["id"]]
    assert all(
        ("eq", "workspace_id", "workspace-1") in query.filters for query in page_queries
    )
    assert all(
        ("lte", "id", boundary.upper_id) in query.filters for query in page_queries
    )


def test_server_cap_smaller_than_requested_does_not_end_pagination():
    source = make_rows(7)
    client = FakeClient(source, server_cap=2)
    repo = FeedbackIntentRepository(client, page_size=5)
    boundary = repo.capture_feedback_boundary()

    rows = repo.load_feedback(all_workspaces=True, boundary=boundary)

    assert [row["id"] for row in rows] == [row["id"] for row in source]
    assert len({row["id"] for row in rows}) == len(source)
    pages = [query for _, query in client.queries if ("lte", "id", boundary.upper_id) in query.filters]
    assert [next((value for op, _, value in page.filters if op == "gt"), None) for page in pages] == [
        None, source[1]["id"], source[3]["id"], source[5]["id"], source[6]["id"]
    ]


def test_server_cap_preserves_total_limit_across_pages():
    repo = FeedbackIntentRepository(FakeClient(make_rows(7), server_cap=2), page_size=5)
    rows = repo.load_feedback(all_workspaces=True, limit=3)
    assert [row["content"] for row in rows] == ["feedback-1", "feedback-2", "feedback-3"]


def test_limit_caps_total_selected_rows_across_workspace_filtered_pages():
    client = FakeClient(make_rows())
    repo = FeedbackIntentRepository(client, page_size=2)
    boundary = repo.capture_feedback_boundary()

    rows = repo.load_feedback(
        workspace_id="workspace-1",
        boundary=boundary,
        limit=3,
    )

    assert [row["content"] for row in rows] == ["feedback-1", "feedback-2", "feedback-3"]
    page_queries = [query for name, query in client.queries if name == "feedback"][-2:]
    assert [query.page_limit for query in page_queries] == [2, 1]
    assert all(
        ("eq", "workspace_id", "workspace-1") in query.filters for query in page_queries
    )
    assert all(
        ("lte", "id", boundary.upper_id) in query.filters for query in page_queries
    )
    assert page_queries[1].filters[-1] == ("gt", "id", rows[1]["id"])


@pytest.mark.parametrize("limit", [0, -1, True, "3"])
def test_repository_rejects_invalid_feedback_limit(limit):
    repo = FeedbackIntentRepository(FakeClient(make_rows()))
    with pytest.raises(ValueError, match="positive integer"):
        repo.load_feedback(all_workspaces=True, limit=limit)


def test_feedback_upper_boundary_excludes_later_ids_and_collection_times():
    client = FakeClient(make_rows(5))
    repo = FeedbackIntentRepository(client, page_size=10)
    boundary = FeedbackInventoryBoundary(
        upper_id="00000000-0000-0000-0000-000000000003",
        upper_collected_at="2026-01-01T00:00:03+00:00",
    )

    rows = repo.load_feedback(all_workspaces=True, boundary=boundary)

    assert [row["content"] for row in rows] == ["feedback-1", "feedback-2", "feedback-3"]


def test_empty_inventory_returns_without_page_queries():
    client = FakeClient([])
    repo = FeedbackIntentRepository(client, page_size=2)

    assert repo.load_feedback(all_workspaces=True) == []


def test_empty_captured_boundary_excludes_rows_inserted_before_page_read():
    client = FakeClient(make_rows(1))
    repo = FeedbackIntentRepository(client)
    empty_boundary = FeedbackInventoryBoundary(None, None)

    assert repo.load_feedback(all_workspaces=True, boundary=empty_boundary) == []
    assert repo.load_all_feedback(boundary=empty_boundary) == []


@pytest.mark.parametrize(
    ("workspace_id", "all_workspaces"),
    [(None, False), ("workspace-1", True)],
)
def test_repository_requires_exactly_one_scope(workspace_id, all_workspaces):
    repo = FeedbackIntentRepository(FakeClient(make_rows()))
    with pytest.raises(ValueError, match="exactly one"):
        repo.load_feedback(workspace_id=workspace_id, all_workspaces=all_workspaces)


def test_feedback_intent_results_use_unique_feedback_conflict_key():
    assert get_conflict_columns("feedback_intent_results") == "feedback_id"
