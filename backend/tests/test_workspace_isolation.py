"""Every workspace route must refuse a user from another workspace."""

import re

import pytest
from fastapi.testclient import TestClient

from app.core import auth, rate_limit
from app.core.auth import get_current_user
from app.db.supabase_client import get_supabase_client
from app.main import app

OTHER = "22222222-2222-4222-8222-222222222222"
USER = "33333333-3333-4333-8333-333333333333"
METHODS = {"get", "post", "put", "patch", "delete"}
SCHEMA = app.openapi()
WORKSPACE_ROUTES = [
    (method, path)
    for path, operations in SCHEMA["paths"].items()
    if "{workspace_id}" in path
    for method in operations
    if method in METHODS
]
PUBLIC_ROUTES = {"/api/v1/health", "/api/v1/youtube/oauth/callback"}


class NoDatabase:
    def __getattr__(self, name):
        raise AssertionError("database reached before the access check")


@pytest.fixture
def outsider(monkeypatch):
    async def not_member(user_id, workspace_id):
        return False

    async def no_role(user_id, workspace_id):
        return None

    monkeypatch.setattr(auth, "verify_workspace_membership", not_member)
    monkeypatch.setattr(auth, "get_workspace_member_role", no_role)
    monkeypatch.setattr(rate_limit.settings, "rate_limit_requests_per_minute", 10000)
    monkeypatch.setattr(rate_limit.settings, "rate_limit_ip_requests_per_minute", 100000)
    app.dependency_overrides[get_current_user] = lambda: {"id": USER}
    app.dependency_overrides[get_supabase_client] = NoDatabase
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _url(path):
    return re.sub(r"\{[^}]+\}", OTHER, path)


def test_route_list_is_not_empty():
    assert len(WORKSPACE_ROUTES) > 20


@pytest.mark.parametrize("method,path", WORKSPACE_ROUTES)
def test_cross_workspace_request_is_refused(outsider, method, path):
    response = outsider.request(method.upper(), _url(path))
    assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    "method,path",
    [
        (method, path)
        for path, operations in SCHEMA["paths"].items()
        if path not in PUBLIC_ROUTES
        for method in operations
        if method in METHODS
    ],
)
def test_route_requires_authentication(method, path):
    with TestClient(app, client=("192.0.2.10", 1)) as client:
        response = client.request(method.upper(), _url(path))
    assert response.status_code == 401, response.text


def test_no_response_schema_exposes_a_token():
    banned = {"access_token", "refresh_token", "client_secret", "service_role_key"}
    for name, schema in SCHEMA["components"]["schemas"].items():
        leaked = banned & set(schema.get("properties", {}))
        assert not leaked, f"{name} exposes {leaked}"
