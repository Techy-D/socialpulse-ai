from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.v1 import alerts
from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.main import app

WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
ENDPOINT = f"/api/v1/workspaces/{WORKSPACE_ID}/alerts/negative-sentiment/evaluate"


@pytest.fixture
def client():
    app.dependency_overrides[require_workspace] = lambda: UUID(WORKSPACE_ID)
    app.dependency_overrides[get_supabase_client] = lambda: object()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_evaluate_negative_sentiment_endpoint(client, monkeypatch):
    calls = []

    def fake_evaluate(db, workspace_id, *, threshold, min_sample_size):
        calls.append(
            {
                "workspace_id": str(workspace_id),
                "threshold": threshold,
                "min_sample_size": min_sample_size,
            }
        )
        return {
            "workspace_id": str(workspace_id),
            "alert_triggered": True,
            "negative_count": 8,
            "analyzed_count": 10,
            "negative_share": 0.8,
            "threshold": threshold,
            "min_sample_size": min_sample_size,
            "notification_count": 2,
        }

    monkeypatch.setattr(
        alerts, "evaluate_negative_sentiment_alert", fake_evaluate
    )

    response = client.post(
        ENDPOINT,
        json={"threshold": 0.6, "min_sample_size": 5},
    )

    assert response.status_code == 200
    assert response.json()["alert_triggered"] is True
    assert response.json()["negative_share"] == 0.8
    assert calls == [
        {
            "workspace_id": WORKSPACE_ID,
            "threshold": 0.6,
            "min_sample_size": 5,
        }
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"threshold": -0.1},
        {"threshold": 1.1},
        {"min_sample_size": 0},
    ],
)
def test_invalid_alert_configuration_returns_422(client, payload):
    response = client.post(ENDPOINT, json=payload)
    assert response.status_code == 422


def test_workspace_authorization_failure_returns_403(monkeypatch):
    def reject_workspace():
        raise HTTPException(status_code=403, detail="Not a workspace member")

    app.dependency_overrides[require_workspace] = reject_workspace
    app.dependency_overrides[get_supabase_client] = lambda: object()

    try:
        with TestClient(app) as test_client:
            response = test_client.post(ENDPOINT, json={})
        assert response.status_code == 403
        assert response.json()["detail"] == "Not a workspace member"
    finally:
        app.dependency_overrides.clear()
