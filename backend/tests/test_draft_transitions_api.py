from types import SimpleNamespace
from uuid import UUID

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
        lambda: _DraftReadClient(),
    )
    monkeypatch.setattr(
        draft_api,
        "transition_draft_status",
        lambda *args, **kwargs: SUCCESS_RESULT,
    )
    async def default_compliance(**_kwargs):
        return {"passed": True, "violations": []}
    monkeypatch.setattr("app.agents.content_graph.get_content_compliance_status", default_compliance)

    yield TestClient(app)
    app.dependency_overrides.clear()


def _transition(client, workspace_id=WS_A, draft_id=DRAFT_ID, **payload):
    return client.post(
        f"/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/transitions",
        json=payload or {"to_status": "awaiting_approval"},
    )


class _DraftReadQuery:
    def select(self, *_args): return self
    def eq(self, *_args): return self
    def limit(self, *_args): return self
    def execute(self):
        return SimpleNamespace(data=[{
            "id": DRAFT_ID, "workspace_id": WS_A, "platform": "instagram",
            "content": '{"caption":"Saved","hashtags":[],"call_to_action":""}',
            "status": "awaiting_approval", "content_revision": 1,
        }])


class _DraftReadClient:
    def table(self, _name): return _DraftReadQuery()


def test_member_can_submit_own_workspace_draft(client):
    response = _transition(client)

    assert response.status_code == 200
    body = response.json()
    assert body["draft_id"] == DRAFT_ID
    assert body["workspace_id"] == WS_A
    assert body["from_status"] == "draft"
    assert body["to_status"] == "awaiting_approval"
    assert body["actor_role"] == "member"


def test_approved_transition_resumes_graph_only_after_rpc_success(client, monkeypatch):
    calls = []
    async def compliant(**kwargs):
        assert kwargs["content_revision"] == 1
        assert kwargs["platform"] == "instagram"
        assert "caption" in kwargs["persisted_content"]
        return {"passed": True, "violations": []}
    monkeypatch.setattr("app.agents.content_graph.get_content_compliance_status", compliant)
    monkeypatch.setattr(
        draft_api,
        "transition_draft_status",
        lambda *args, **kwargs: {**SUCCESS_RESULT, "to_status": "approved"},
    )
    async def resume(**kwargs):
        calls.append(kwargs)
        return {"outcome": "approved"}
    monkeypatch.setattr("app.agents.content_graph.resume_content_graph", resume)

    response = _transition(client, to_status="approved")

    assert response.status_code == 200
    assert calls == [{"workspace_id": UUID(WS_A), "draft_id": UUID(DRAFT_ID), "decision": "approved", "content_revision": 1}]
    assert response.json()["graph_resume_status"] == "completed"


def test_compliance_blocked_checkpoint_cannot_be_approved(client, monkeypatch):
    async def blocked(**kwargs):
        return {"passed": False, "violations": [{"code": "forbidden_topic"}]}

    monkeypatch.setattr("app.agents.content_graph.get_content_compliance_status", blocked)
    monkeypatch.setattr(
        draft_api, "transition_draft_status",
        lambda *args, **kwargs: pytest.fail("blocked draft must not reach the approval RPC"),
    )
    response = _transition(client, to_status="approved")
    assert response.status_code == 409
    assert "compliance" in response.json()["detail"].casefold()


def test_missing_current_revision_checkpoint_fails_closed(client, monkeypatch):
    from app.agents.content_graph import ComplianceCheckpointError
    async def missing(**kwargs):
        raise ComplianceCheckpointError("no checkpoint")
    monkeypatch.setattr("app.agents.content_graph.get_content_compliance_status", missing)
    monkeypatch.setattr(draft_api, "transition_draft_status",
        lambda *args, **kwargs: pytest.fail("missing checkpoint must not reach approval RPC"))
    response = _transition(client, to_status="approved")
    assert response.status_code == 503


def test_malformed_compliance_checkpoint_fails_closed_before_rpc(client, monkeypatch):
    from app.agents.content_graph import ComplianceCheckpointError

    async def malformed(**kwargs):
        raise ComplianceCheckpointError("invalid persisted checks")

    monkeypatch.setattr("app.agents.content_graph.get_content_compliance_status", malformed)
    monkeypatch.setattr(
        draft_api, "transition_draft_status",
        lambda *args, **kwargs: pytest.fail("malformed compliance state must block the approval RPC"),
    )
    response = _transition(client, to_status="approved")
    assert response.status_code == 503
    assert "not applied" in response.json()["detail"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workspace_id", WS_B),
        ("draft_id", WS_B),
        ("to_status", "rejected"),
    ],
)
def test_transition_response_identity_must_match_request(client, monkeypatch, field, value):
    result = {**SUCCESS_RESULT, "to_status": "approved", field: value}
    calls = []
    monkeypatch.setattr(draft_api, "transition_draft_status", lambda *args, **kwargs: result)
    monkeypatch.setattr(
        "app.agents.content_graph.resume_content_graph",
        lambda **kwargs: calls.append(kwargs),
    )

    response = _transition(client, to_status="approved")

    assert response.status_code == 502
    assert "may be committed" in response.json()["detail"]
    assert calls == []


class _RecoveryQuery:
    def __init__(self, data):
        self.data = data
        self.filters = {}

    def select(self, _columns):
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, _count):
        return self

    def execute(self):
        return SimpleNamespace(data=self.data)


class _RecoveryClient:
    def __init__(self):
        self.queries = {}

    def table(self, table_name):
        data = {
            "drafts": [{
                "id": DRAFT_ID,
                "workspace_id": WS_A,
                "platform": "instagram",
                "content": '{"caption":"Saved","hashtags":[],"call_to_action":""}',
                "content_revision": 1,
                "status": "approved",
                "updated_at": "2026-12-12T10:00:01+00:00",
            }],
            "audit_logs": [{
                "workspace_id": WS_A,
                "actor_id": USER_ID,
                "action": "draft.status_changed",
                "entity_type": "draft",
                "entity_id": DRAFT_ID,
                "details": {
                    "from_status": "awaiting_approval",
                    "to_status": "approved",
                    "actor_role": "admin",
                    "approval_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                },
                "created_at": "2026-12-12T10:00:01+00:00",
            }],
        }[table_name]
        query = _RecoveryQuery(data)
        self.queries[table_name] = query
        return query


def test_committed_transition_retry_is_verified_and_graph_resume_is_retryable(client, monkeypatch):
    rpc_calls = 0

    def transition(*_args, **_kwargs):
        nonlocal rpc_calls
        rpc_calls += 1
        if rpc_calls == 1:
            return {**SUCCESS_RESULT, "to_status": "approved"}
        raise APIError({"code": "P0001", "message": "Already transitioned"})

    resume_calls = 0

    async def resume(**_kwargs):
        nonlocal resume_calls
        resume_calls += 1
        if resume_calls == 1:
            raise OSError("checkpoint temporarily unavailable")
        return {"outcome": "approved"}

    recovery_client = _RecoveryClient()
    monkeypatch.setattr(draft_api, "transition_draft_status", transition)
    monkeypatch.setattr(draft_api, "get_supabase_client", lambda: recovery_client)
    monkeypatch.setattr("app.agents.content_graph.resume_content_graph", resume)

    pending = _transition(client, to_status="approved")
    assert pending.status_code == 200
    assert pending.json()["to_status"] == "approved"
    assert pending.json()["graph_resume_status"] == "pending"

    recovered = _transition(client, to_status="approved")
    assert recovered.status_code == 200
    assert recovered.json()["graph_resume_status"] == "completed"
    assert recovered.json()["approval_id"] == "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    assert rpc_calls == 2
    assert resume_calls == 2

    duplicate = _transition(client, to_status="approved")
    assert duplicate.status_code == 200
    assert duplicate.json()["graph_resume_status"] == "completed"
    assert rpc_calls == 3
    assert resume_calls == 3


def test_committed_transition_recovery_uses_workspace_draft_and_actor_audit_scope():
    client = _RecoveryClient()
    recovered = draft_api._recover_committed_transition(
        client,
        workspace_id=UUID(WS_A),
        draft_id=UUID(DRAFT_ID),
        actor_id=UUID(USER_ID),
        to_status="approved",
    )

    assert recovered["from_status"] == "awaiting_approval"
    assert recovered["to_status"] == "approved"
    assert client.queries["drafts"].filters == {
        "id": DRAFT_ID,
        "workspace_id": WS_A,
    }
    assert client.queries["audit_logs"].filters == {
        "workspace_id": WS_A,
        "entity_type": "draft",
        "entity_id": DRAFT_ID,
        "action": "draft.status_changed",
    }


def test_failed_transition_never_resumes_graph(client, monkeypatch):
    calls = []
    monkeypatch.setattr(draft_api, "_recover_committed_transition", lambda *args, **kwargs: None)
    def fail(*args, **kwargs):
        raise APIError({"code": "P0001", "message": "Transition denied"})
    monkeypatch.setattr(draft_api, "transition_draft_status", fail)
    monkeypatch.setattr("app.agents.content_graph.resume_content_graph", lambda **kwargs: calls.append(kwargs))

    response = _transition(client, to_status="approved")

    assert response.status_code == 409
    assert calls == []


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
