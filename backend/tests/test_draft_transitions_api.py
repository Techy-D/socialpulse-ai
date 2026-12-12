import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.api.v1 import draft_transitions as draft_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.main import app

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"
DRAFT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
USER_ID = "33333333-3333-3333-3333-333333333333"

SUCCESS_RESULT = {
    "draft_id": DRAFT_ID,
    "workspace_id": WS_A,
    "from_status": "draft",
    "to_status": "awaiting_approval",
    "actor_role": "member",
    "approval_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    "updated_at": "2026-12-12T10:00:00+00:00",
}


@pytest.fixture
def client(monkeypatch):
    async def fake_verify(user_id, workspace_id):
        return workspace_id == WS_A

    app.dependency_overrides[get_current_user] = lambda: {"id": USER_ID}
    monkeypatch.setattr(
        auth_module,
        "verify_workspace_membership",
        fake_verify,
    )
    monkeypatch.setattr(
        draft_api,
        "get_supabase_client",
        lambda: object(),
    )
    monkeypatch.setattr(
        draft_api,
        "transition_draft_status",
        lambda *args, **kwargs: SUCCESS_RESULT,
    )

    yield TestClient(app)
    app.dependency_overrides.clear()


def _transition(client, workspace_id=WS_A, draft_id=DRAFT_ID, **payload):
    return client.post(
        f"/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/transitions",
        json=payload or {"to_status": "awaiting_approval"},
    )


def test_member_can_submit_own_workspace_draft(client):
    response = _transition(client)

    assert response.status_code == 200
    body = response.json()
    assert body["draft_id"] == DRAFT_ID
    assert body["workspace_id"] == WS_A
    assert body["from_status"] == "draft"
    assert body["to_status"] == "awaiting_approval"
    assert body["actor_role"] == "member"


def test_unsupported_status_is_rejected(client, monkeypatch):
    def should_not_run(*args, **kwargs):
        pytest.fail("Transition service should not run for an unsupported status")

    monkeypatch.setattr(draft_api, "transition_draft_status", should_not_run)

    response = _transition(client, to_status="review")

    assert response.status_code == 422


def test_extra_request_fields_are_rejected(client):
    response = _transition(
        client,
        to_status="awaiting_approval",
        unexpected="value",
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("error_code", "expected_status"),
    [
        ("42501", 403),
        ("P0002", 404),
        ("P0001", 409),
        ("08006", 503),
    ],
)
def test_database_errors_are_mapped_to_safe_http_responses(
    client,
    monkeypatch,
    error_code,
    expected_status,
):
    def fail(*args, **kwargs):
        raise APIError(
            {
                "code": error_code,
                "message": "Internal database error",
            }
        )

    monkeypatch.setattr(draft_api, "transition_draft_status", fail)

    response = _transition(client)

    assert response.status_code == expected_status
    assert "Internal database error" not in response.text


def test_unexpected_failure_returns_generic_503(client, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("Sensitive internal detail")

    monkeypatch.setattr(draft_api, "transition_draft_status", fail)

    response = _transition(client)

    assert response.status_code == 503
    assert "Sensitive internal detail" not in response.text


def test_non_member_cannot_access_another_workspace(client):
    response = _transition(client, workspace_id=WS_B)

    assert response.status_code == 403


def test_unauthenticated_request_is_rejected(client):
    app.dependency_overrides.clear()

    response = _transition(client)

    assert response.status_code == 401


def test_invalid_workspace_id_is_rejected(client):
    response = client.post(
        f"/api/v1/workspaces/not-a-uuid/drafts/{DRAFT_ID}/transitions",
        json={"to_status": "awaiting_approval"},
    )

    assert response.status_code == 422


def test_invalid_draft_id_is_rejected(client):
    response = client.post(
        f"/api/v1/workspaces/{WS_A}/drafts/not-a-uuid/transitions",
        json={"to_status": "awaiting_approval"},
    )

    assert response.status_code == 422
