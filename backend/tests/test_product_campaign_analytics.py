from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from metric_fixture_helpers import measured_snapshot

from app.api.v1 import analytics as analytics_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.main import app

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"

ACC_A = "aaaaaaaa-0000-0000-0000-000000000001"
ACC_B = "bbbbbbbb-0000-0000-0000-000000000001"

PRODUCT_A = "cccccccc-0000-0000-0000-000000000001"
PRODUCT_B = "dddddddd-0000-0000-0000-000000000001"


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.filters = {}
        self.in_filters = {}

    def select(self, columns):
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def in_(self, column, values):
        self.in_filters[column] = list(values)
        return self

    def order(self, column, desc=False):
        return self

    def range(self, start, end):
        return self

    def execute(self):
        rows = self.client.tables.get(self.table, [])

        rows = [
            row for row in rows
            if all(row.get(key) == value for key, value in self.filters.items())
            and all(
                row.get(key) in values
                for key, values in self.in_filters.items()
            )
        ]

        return SimpleNamespace(data=rows)


class FakeClient:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return FakeQuery(self, name)


def make_post(post_id, account_id, content, views, recorded_at):
    return {
        "id": post_id,
        "social_account_id": account_id,
        "content": content,
        "post_type": "video",
        "status": "published",
        "published_at": "2026-12-10T09:00:00+00:00",
        "post_metrics": [
            measured_snapshot({
                "recorded_at": recorded_at,
                "views": views,
                "reach": views,
                "impressions": views,
                "likes": 20,
                "comments": 5,
                "shares": 3,
            })
        ],
    }


@pytest.fixture
def db():
    return FakeClient({
        "social_accounts": [
            {
                "id": ACC_A,
                "workspace_id": WS_A,
                "platform": "instagram",
            },
            {
                "id": ACC_B,
                "workspace_id": WS_B,
                "platform": "youtube",
            },
        ],
        "products": [
            {
                "id": PRODUCT_A,
                "workspace_id": WS_A,
                "name": "Demo Camera",
                "description": "A compact camera",
                "category": "electronics",
                "keywords": ["camera", "photography"],
            },
            {
                "id": PRODUCT_B,
                "workspace_id": WS_B,
                "name": "Other Camera",
                "description": "Another camera",
                "category": "electronics",
                "keywords": ["camera"],
            },
        ],
        "posts": [
            make_post(
                "post-1", ACC_A,
                "Our new camera makes photography easier.",
                1000, "2026-12-11T00:00:00+00:00",
            ),
            make_post(
                "post-2", ACC_A,
                "Capture beautiful moments with this camera.",
                2000, "2026-12-12T00:00:00+00:00",
            ),
            make_post(
                "post-3", ACC_B,
                "Explore our camera collection.",
                9000, "2026-12-13T00:00:00+00:00",
            ),
        ],
    })


@pytest.fixture
def client(db, monkeypatch):
    async def fake_verify(user_id, workspace_id):
        return workspace_id == WS_A

    app.dependency_overrides[get_current_user] = (
        lambda: {"id": "user-1"}
    )

    monkeypatch.setattr(
        auth_module,
        "verify_workspace_membership",
        fake_verify,
    )
    monkeypatch.setattr(
        analytics_api,
        "get_supabase_client",
        lambda: db,
    )

    yield TestClient(app)

    app.dependency_overrides.clear()


def test_product_performance_returns_historical_metrics(client):
    response = client.get(
        f"/api/v1/workspaces/{WS_A}/analytics/"
        f"products/{PRODUCT_A}/performance"
    )

    assert response.status_code == 200

    body = response.json()

    assert body["subject_type"] == "product"
    assert body["subject_id"] == PRODUCT_A
    assert body["sample_size"] == 2
    assert body["status"] == "ok"
    assert body["metrics"]["views"]["mean"] == pytest.approx(1500)


def test_product_performance_excludes_other_workspaces(client):
    response = client.get(
        f"/api/v1/workspaces/{WS_A}/analytics/"
        f"products/{PRODUCT_A}/performance"
    )

    assert response.status_code == 200

    body = response.json()

    assert body["sample_size"] == 2
    assert body["metrics"]["views"]["mean"] == pytest.approx(1500)


def test_topic_performance_returns_matching_posts(client):
    response = client.get(
        f"/api/v1/workspaces/{WS_A}/analytics/"
        "topics/photography/performance"
    )

    assert response.status_code == 200

    body = response.json()

    assert body["subject_type"] == "topic"
    assert body["subject"] == "photography"
    assert body["sample_size"] >= 1

def test_product_from_another_workspace_returns_404(client):
    response = client.get(
        f"/api/v1/workspaces/{WS_A}/analytics/"
        f"products/{PRODUCT_B}/performance"
    )

    assert response.status_code == 404


def test_product_performance_uses_latest_metric_snapshot(client, db):
    post = next(
        row for row in db.tables["posts"]
        if row["id"] == "post-1"
    )

    post["post_metrics"].append(measured_snapshot({
        "recorded_at": "2026-12-10T00:00:00+00:00",
        "views": 5000,
        "reach": 5000,
        "impressions": 5000,
        "likes": 100,
        "comments": 20,
        "shares": 10,
    }))

    response = client.get(
        f"/api/v1/workspaces/{WS_A}/analytics/"
        f"products/{PRODUCT_A}/performance"
    )

    assert response.status_code == 200
    assert response.json()["metrics"]["views"]["mean"] == pytest.approx(1500)


def test_topic_without_matching_posts_returns_insufficient_data(client):
    response = client.get(
        f"/api/v1/workspaces/{WS_A}/analytics/"
        "topics/underwater-astronomy/performance"
    )

    assert response.status_code == 200

    body = response.json()

    assert body["sample_size"] == 0
    assert body["status"] == "insufficient_data"
    assert body["metrics"]["views"]["mean"] is None
