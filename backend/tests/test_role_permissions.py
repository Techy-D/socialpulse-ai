"""Audit-log reading and YouTube connection are limited to owners and admins."""

import pytest
from fastapi.testclient import TestClient

from app.core import auth
from app.core.auth import get_current_user
from app.main import app

WORKSPACE = "11111111-1111-4111-8111-111111111111"
ROUTES = [
    ("GET", f"/api/v1/workspaces/{WORKSPACE}/audit-logs"),
    ("POST", f"/api/v1/workspaces/{WORKSPACE}/youtube/oauth/authorize"),
]


@pytest.mark.parametrize("method,url", ROUTES)
def test_member_is_refused(monkeypatch, method, url):
    async def member(user_id, workspace_id):
        return "member"

    monkeypatch.setattr(auth, "get_workspace_member_role", member)
    app.dependency_overrides[get_current_user] = lambda: {"id": "u1"}
    try:
        with TestClient(app, client=("192.0.2.20", 1)) as client:
            response = client.request(method, url)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["detail"] == "Insufficient workspace permissions"
