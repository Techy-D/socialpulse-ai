from datetime import UTC, datetime

import pytest

from app.api.v1 import opportunity_routes as routes

WS = "11111111-1111-1111-1111-111111111111"


class Query:
    def __init__(self, rows, client):
        self.rows = rows
        self.client = client
        self.filters = []
        self.maximum = None
        self.desc = False

    def select(self, _): return self
    def eq(self, key, value): self.filters.append((key, "eq", value)); return self
    def lte(self, key, value): self.filters.append((key, "lte", value)); return self
    def gt(self, key, value): self.filters.append((key, "gt", value)); return self
    def order(self, _, desc=False): self.desc = desc; return self
    def limit(self, value): self.maximum = value; return self
    def execute(self):
        rows = list(self.rows)
        for key, operation, value in self.filters:
            if operation == "eq": rows = [r for r in rows if str(r.get(key)) == str(value)]
            if operation == "lte": rows = [r for r in rows if str(r.get(key)) <= str(value)]
            if operation == "gt": rows = [r for r in rows if str(r.get(key)) > str(value)]
        rows.sort(key=lambda r: r["id"], reverse=self.desc)
        result = rows[: min(self.maximum or len(rows), 2)]
        response = type("Response", (), {"data": result})()
        if self.desc and self.maximum == 1 and self.client.after_upper:
            callback, self.client.after_upper = self.client.after_upper, None
            callback()
        return response


class Client:
    def __init__(self, rows, after_upper=None):
        self.rows = rows
        self.after_upper = after_upper
    def table(self, _): return Query(self.rows, self)


def row(num, workspace=WS, platform="instagram"):
    rid = f"aaaaaaaa-aaaa-aaaa-aaaa-{num:012d}"
    now = datetime.now(UTC).isoformat()
    return {"id": rid, "workspace_id": workspace, "trend_id": None,
        "platform": platform, "content": {"caption": f"draft {num}", "hashtags": [], "call_to_action": ""},
        "status": "draft", "created_at": now, "updated_at": now}


@pytest.mark.asyncio
async def test_retrieval_continues_across_server_cap_and_isolates_scope(monkeypatch):
    current = row(4)
    rows = [row(1), row(2), row(3), current, row(5, platform="linkedin"), row(6, workspace="22222222-2222-2222-2222-222222222222")]
    monkeypatch.setattr(routes, "get_supabase_client", lambda: Client(rows))
    monkeypatch.setattr("app.analytics.embedding_support.build_embedding_provider", lambda: object())
    captured = []

    async def start(**kwargs): captured.append(kwargs)

    monkeypatch.setattr("app.agents.content_graph.start_content_graph", start)
    draft = routes.OpportunityDraftResponse.model_validate(current)
    await routes._initialize_draft_review_checkpoints(
        __import__("uuid").UUID(WS),
        routes.ContentGenerationRequest.model_validate({"brand_profile": {"brand_name": "x"}, "topic": "y"}),
        [draft],
    )
    references = captured[0]["comparison_drafts"]
    assert [item["id"] for item in references] == [row(i)["id"] for i in (1, 2, 3)]
    assert all(item["workspace_id"] == WS and item["platform"] == "instagram" for item in references)


@pytest.mark.asyncio
async def test_later_insert_below_uuid_upper_bound_may_be_observed(monkeypatch):
    current = row(9)
    rows = [row(1), row(2), row(8), current]
    inserted = row(5)
    monkeypatch.setattr(routes, "get_supabase_client", lambda: Client(rows, lambda: rows.append(inserted)))
    monkeypatch.setattr("app.analytics.embedding_support.build_embedding_provider", lambda: object())
    captured = []

    async def start(**kwargs): captured.append(kwargs)

    monkeypatch.setattr("app.agents.content_graph.start_content_graph", start)
    draft = routes.OpportunityDraftResponse.model_validate(current)
    await routes._initialize_draft_review_checkpoints(
        __import__("uuid").UUID(WS),
        routes.ContentGenerationRequest.model_validate({"brand_profile": {"brand_name": "x"}, "topic": "y"}),
        [draft],
    )
    assert inserted["id"] in [item["id"] for item in captured[0]["comparison_drafts"]]
