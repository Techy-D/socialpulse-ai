
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import publishing_queue as queue_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.main import app

WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
SCHEDULE_ID = "33333333-3333-3333-3333-333333333333"
USER_ID = "44444444-4444-4444-4444-444444444444"


@pytest.fixture
def client(monkeypatch):
    app.dependency_overrides[get_current_user] = lambda: {
        "id": USER_ID,
        "email": "test@example.com",
    }
    async def fake_verify_workspace_membership(*args, **kwargs):
        return True

    async def fake_get_workspace_member_role(*args, **kwargs):
        return "admin"

    monkeypatch.setattr(
        auth_module,
        "get_workspace_member_role",
        fake_get_workspace_member_role,
    )

    monkeypatch.setattr(
        auth_module,
        "verify_workspace_membership",
        fake_verify_workspace_membership,
    )

    monkeypatch.setattr(queue_api, "get_supabase_client", lambda: object())

    yield TestClient(app)
    app.dependency_overrides.clear()


def test_reschedule_requires_timezone_aware_future_time(client, monkeypatch):
    called = {}

    def fake_reschedule(*args, **kwargs):
        called.update(kwargs)
        return {"schedule_id": SCHEDULE_ID, "status": "scheduled"}

    monkeypatch.setattr(queue_api, "reschedule_schedule", fake_reschedule)

    response = client.post(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue/{SCHEDULE_ID}/reschedule",
        json={
            "scheduled_at": (
                datetime.now(UTC) + timedelta(days=2)
            ).isoformat()
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "scheduled"
    assert called["schedule_id"] == UUID(SCHEDULE_ID)


def test_reschedule_rejects_naive_datetime(client):
    response = client.post(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue/{SCHEDULE_ID}/reschedule",
        json={"scheduled_at": "2027-01-10T10:00:00"},
    )

    assert response.status_code == 422


def test_drop_scheduled_post(client, monkeypatch):
    called = {}

    def fake_drop(*args, **kwargs):
        called.update(kwargs)
        return {"schedule_id": SCHEDULE_ID, "status": "discarded"}

    monkeypatch.setattr(queue_api, "drop_scheduled_post", fake_drop)

    response = client.post(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue/{SCHEDULE_ID}/drop",
        json={"comment": "No longer required"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "discarded"
    assert called["schedule_id"] == UUID(SCHEDULE_ID)
    assert called["comment"] == "No longer required"


def test_list_publishing_queue_passes_filters(client, monkeypatch):
    called = {}

    def fake_list(*args, **kwargs):
        called.update(kwargs)
        return [{"id": SCHEDULE_ID, "draft": {"status": "scheduled"}}]

    monkeypatch.setattr(queue_api, "list_publishing_queue", fake_list)

    response = client.get(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue",
        params={
            "draft_status": "scheduled",
            "limit": 10,
            "offset": 5,
        },
    )

    assert response.status_code == 200
    assert len(response.json()["items"]) == 1
    assert called["draft_status"] == "scheduled"
    assert called["limit"] == 10
    assert called["offset"] == 5


def test_list_rejects_invalid_limit(client):
    response = client.get(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue",
        params={"limit": 101},
    )

    assert response.status_code == 422


def test_list_rejects_invalid_date_range(client):
    response = client.get(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue",
        params={
            "start_at": "2027-01-12T10:00:00+00:00",
            "end_at": "2027-01-10T10:00:00+00:00",
        },
    )

    assert response.status_code == 422

def test_reschedule_rejects_workspace_member(client, monkeypatch):
    async def fake_member_role(*args, **kwargs):
        return "member"

    monkeypatch.setattr(
        auth_module,
        "get_workspace_member_role",
        fake_member_role,
    )

    def should_not_reschedule(*args, **kwargs):
        pytest.fail("Reschedule must not run for a regular member")

    monkeypatch.setattr(
        queue_api,
        "reschedule_schedule",
        should_not_reschedule,
    )

    response = client.post(
        f"/api/v1/workspaces/{WORKSPACE_ID}/publishing-queue/{SCHEDULE_ID}/reschedule",
        json={
            "scheduled_at": (
                datetime.now(UTC) + timedelta(days=2)
            ).isoformat()
        },
    )

    assert response.status_code == 403
