
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.main import app

FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "platform"
    / "audit_logs.json"
)
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
WORKSPACE_ID = FIXTURE["workspace_id"]
ENDPOINT = f"/api/v1/workspaces/{WORKSPACE_ID}/audit-logs"


class FakeAuditQuery:
    def __init__(self, rows):
        self.rows = rows
        self.workspace_id = None
        self.start = 0
        self.end = 50

    def select(self, columns):
        assert "access_token" not in columns
        assert "refresh_token" not in columns
        return self

    def eq(self, column, value):
        assert column == "workspace_id"
        self.workspace_id = value
        return self

    def order(self, column, desc=False):
        assert column == "created_at"
        assert desc is True
        return self

    def range(self, start, end):
        self.start = start
        self.end = end
        return self

    def execute(self):
        filtered = [
            row for row in self.rows
            if row["workspace_id"] == self.workspace_id
        ]
        return SimpleNamespace(data=filtered[self.start:self.end + 1])


class FakeSupabase:
    def __init__(self, rows):
        self.rows = rows
        self.query = None

    def table(self, name):
        assert name == "audit_logs"
        self.query = FakeAuditQuery(self.rows)
        return self.query


@pytest.fixture
def seeded_client():
    fake_db = FakeSupabase(FIXTURE["items"])
    app.dependency_overrides[require_workspace] = lambda: UUID(WORKSPACE_ID)
    app.dependency_overrides[get_supabase_client] = lambda: fake_db

    with TestClient(app) as test_client:
        yield test_client, fake_db

    app.dependency_overrides.clear()


def test_audit_logs_only_returns_requested_workspace(seeded_client):
    client, fake_db = seeded_client

    response = client.get(ENDPOINT)

    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["workspace_id"] == WORKSPACE_ID
    assert fake_db.query.workspace_id == WORKSPACE_ID
    assert body["has_more"] is False


def test_audit_logs_pagination(seeded_client):
    client, _ = seeded_client

    response = client.get(f"{ENDPOINT}?limit=1&offset=0")

    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert len(body["items"]) == 1


@pytest.mark.parametrize(
    "query",
    ["?limit=0", "?limit=101", "?offset=-1"],
)
def test_audit_logs_rejects_invalid_pagination(seeded_client, query):
    client, _ = seeded_client

    response = client.get(ENDPOINT + query)

    assert response.status_code == 422


def test_audit_logs_rejects_non_members(monkeypatch):
    def reject_workspace():
        raise HTTPException(status_code=403, detail="Not a workspace member")

    app.dependency_overrides[require_workspace] = reject_workspace
    app.dependency_overrides[get_supabase_client] = lambda: FakeSupabase([])

    try:
        with TestClient(app) as client:
            response = client.get(ENDPOINT)

        assert response.status_code == 403
    finally:
        app.dependency_overrides.clear()
