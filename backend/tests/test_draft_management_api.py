from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import draft_management as api
from app.core import auth
from app.core.auth import get_current_user
from app.main import app
from app.services import draft_management as service

WS = "11111111-1111-1111-1111-111111111111"
DRAFT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
USER = "33333333-3333-3333-3333-333333333333"
CONTEXT = {"brand_profile": {"brand_name": "Northstar Organics"}, "topic": "skincare"}
CONTENT = {"caption": "A routine", "hashtags": ["#care"], "call_to_action": "Explore"}
NOW = datetime.now(UTC).isoformat()


@pytest.fixture
def client(monkeypatch):
    async def member(user_id, workspace_id):
        return str(workspace_id) == WS
    app.dependency_overrides[get_current_user] = lambda: {"id": USER}
    monkeypatch.setattr(auth, "verify_workspace_membership", member)
    yield TestClient(app)
    app.dependency_overrides.clear()


def saved_row(**changes):
    return {"id": DRAFT, "workspace_id": WS, "trend_id": None, "platform": "instagram",
        "content": CONTENT, "status": "draft", "content_revision": 1,
        "created_at": NOW, "updated_at": NOW, **changes}


def test_save_creates_v1_and_initializes_compliance(client, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "create_draft", lambda **kw: calls.append(kw) or saved_row())
    from app.llm.schemas.content_generation import ContentGenerationRequest
    monkeypatch.setattr(api, "_trusted_review_context", lambda *_args: ContentGenerationRequest.model_validate(CONTEXT))
    reviews = []
    monkeypatch.setattr(api, "_start_review", lambda *args: reviews.append(args))
    response = client.post(f"/api/v1/workspaces/{WS}/drafts", json={
        "platform": "instagram", "content": CONTENT, "review_context": CONTEXT,
        "trend_id": None, "reason": "initial",
    })
    assert response.status_code == 201
    assert response.json()["content_revision"] == 1
    assert calls[0]["actor_id"] == UUID(USER)
    assert reviews and reviews[0][1]["id"] == DRAFT


def test_edit_appends_revision_and_revalidates(client, monkeypatch):
    updated = saved_row(content={**CONTENT, "caption": "Edited"}, content_revision=2)
    monkeypatch.setattr(service, "get_draft", lambda **kw: saved_row())
    calls = []
    monkeypatch.setattr(service, "update_draft", lambda **kw: calls.append(kw) or updated)
    from app.llm.schemas.content_generation import ContentGenerationRequest
    monkeypatch.setattr(api, "_trusted_review_context", lambda *_args: ContentGenerationRequest.model_validate(CONTEXT))
    reviews = []
    monkeypatch.setattr(api, "_start_review", lambda *args: reviews.append(args))
    response = client.patch(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}", json={
        "expected_revision": 1, "content": updated["content"], "review_context": CONTEXT,
    })
    assert response.status_code == 200
    assert response.json()["content_revision"] == 2
    assert calls[0]["change_type"] == "edit" and calls[0]["expected_revision"] == 1
    assert reviews


def test_edit_rejects_noneditable_status_before_write(client, monkeypatch):
    monkeypatch.setattr(service, "get_draft", lambda **kw: saved_row(status="approved"))
    monkeypatch.setattr(service, "update_draft", lambda **kw: pytest.fail("approved draft cannot be edited"))
    response = client.patch(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}", json={
        "expected_revision": 1, "content": CONTENT, "review_context": CONTEXT,
    })
    assert response.status_code == 409


def test_regenerate_uses_existing_agent_and_appends_version(client, monkeypatch):
    monkeypatch.setattr(service, "get_draft", lambda **kw: saved_row())
    monkeypatch.setattr(service, "authorize_draft_update", lambda **kw: {"authorized": True})
    async def generate(_request):
        from app.llm.schemas.content_generation import ContentDrafts
        data = {"instagram": CONTENT,
            "youtube": {"title": "Title", "script": "Walkthrough", "description": "Info"},
            "linkedin": {"post": "A post", "hashtags": [], "call_to_action": ""}}
        return {"content": ContentDrafts.model_validate(data).model_dump_json()}
    monkeypatch.setattr("app.llm.agents.content_generation_agent.generate_content_drafts", generate)
    updates = []
    monkeypatch.setattr(service, "update_draft", lambda **kw: updates.append(kw) or saved_row(content_revision=2))
    from app.llm.schemas.content_generation import ContentGenerationRequest
    monkeypatch.setattr(api, "_trusted_review_context", lambda *_args: ContentGenerationRequest.model_validate(CONTEXT))
    monkeypatch.setattr(api, "_start_review", lambda *args: None)
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/regenerate", json={
        "expected_revision": 1, "review_context": CONTEXT,
    })
    assert response.status_code == 200
    assert response.json()["content_revision"] == 2
    assert updates[0]["change_type"] == "regenerate"


def test_unauthorized_regeneration_does_not_call_provider(client, monkeypatch):
    from postgrest.exceptions import APIError

    monkeypatch.setattr(service, "get_draft", lambda **kw: saved_row())
    monkeypatch.setattr(service, "authorize_draft_update",
        lambda **kw: (_ for _ in ()).throw(APIError({"code": "42501", "message": "denied"})))
    async def unexpected_provider(*_args, **_kwargs):
        pytest.fail("provider must not run before authoritative authorization")
    monkeypatch.setattr("app.llm.agents.content_generation_agent.generate_content_drafts", unexpected_provider)
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/regenerate", json={
        "expected_revision": 1, "review_context": CONTEXT,
    })
    assert response.status_code == 403


def test_unauthorized_regeneration_retry_does_not_start_review(client, monkeypatch):
    from postgrest.exceptions import APIError

    monkeypatch.setattr(service, "get_draft", lambda **kw: saved_row(content_revision=2))
    monkeypatch.setattr(service, "authorize_draft_update",
        lambda **kw: (_ for _ in ()).throw(APIError({"code": "42501", "message": "denied"})))
    monkeypatch.setattr(api, "_start_review", lambda *_args: pytest.fail("unauthorized retry cannot start review"))
    async def unexpected_provider(*_args, **_kwargs):
        pytest.fail("retry must not invoke provider")
    monkeypatch.setattr("app.llm.agents.content_generation_agent.generate_content_drafts", unexpected_provider)
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/regenerate", json={
        "expected_revision": 1, "review_context": CONTEXT,
    })
    assert response.status_code == 403


def test_authorized_regeneration_retry_recovers_without_second_provider_call(client, monkeypatch):
    from app.llm.schemas.content_generation import ContentGenerationRequest

    current = saved_row(content_revision=2)
    monkeypatch.setattr(service, "get_draft", lambda **kw: current)
    auth_calls = []
    monkeypatch.setattr(service, "authorize_draft_update",
        lambda **kw: auth_calls.append(kw) or {"authorized": True, "replayed": True})
    monkeypatch.setattr(api, "_trusted_review_context",
        lambda *_args: ContentGenerationRequest.model_validate(CONTEXT))
    reviews = []
    monkeypatch.setattr(api, "_start_review", lambda *args: reviews.append(args))
    async def unexpected_provider(*_args, **_kwargs):
        pytest.fail("authorized replay must reuse persisted generation")
    monkeypatch.setattr("app.llm.agents.content_generation_agent.generate_content_drafts", unexpected_provider)
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/regenerate", json={
        "expected_revision": 1, "review_context": CONTEXT,
    })
    assert response.status_code == 200
    assert auth_calls[0]["actor_id"] == UUID(USER)
    assert auth_calls[0]["change_type"] == "regenerate"
    assert auth_calls[0]["expected_revision"] == 1
    assert len(reviews) == 1


def test_review_recovery_requires_authenticated_user(client):
    app.dependency_overrides.clear()
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/review", json={"review_context": CONTEXT})
    assert response.status_code == 401


def test_review_recovery_denies_member_not_authorized_for_draft(client, monkeypatch):
    from postgrest.exceptions import APIError

    monkeypatch.setattr(service, "get_draft", lambda **_: saved_row())
    monkeypatch.setattr(service, "authorize_draft_update",
        lambda **_: (_ for _ in ()).throw(APIError({"code": "42501", "message": "denied"})))
    monkeypatch.setattr(api, "_start_review", lambda *_: pytest.fail("unauthorized user reached review"))
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/review", json={"review_context": CONTEXT})
    assert response.status_code == 503


def test_authorized_draft_owner_can_recover_review(client, monkeypatch):
    from app.llm.schemas.content_generation import ContentGenerationRequest

    monkeypatch.setattr(service, "get_draft", lambda **_: saved_row())
    auth_calls = []
    monkeypatch.setattr(service, "authorize_draft_update",
        lambda **kwargs: auth_calls.append(kwargs) or {"authorized": True})
    monkeypatch.setattr(api, "_trusted_review_context",
        lambda *_: ContentGenerationRequest.model_validate(CONTEXT))
    reviews = []
    monkeypatch.setattr(api, "_start_review", lambda *args: reviews.append(args))
    response = client.post(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/review", json={"review_context": CONTEXT})
    assert response.status_code == 200
    assert auth_calls[0]["actor_id"] == UUID(USER)
    assert auth_calls[0]["change_type"] == "edit"
    assert auth_calls[0]["expected_revision"] == 1
    assert len(reviews) == 1


def test_version_history_is_bounded_and_compare_is_draft_scoped(monkeypatch):
    calls = []
    class Query:
        def select(self, value): calls.append(("select", value)); return self
        def eq(self, key, value): calls.append(("eq", key, value)); return self
        def lt(self, key, value): calls.append(("lt", key, value)); return self
        def in_(self, key, value): calls.append(("in", key, value)); return self
        def order(self, key, desc=False): calls.append(("order", key, desc)); return self
        def range(self, start, end): calls.append(("range", start, end)); return self
        def execute(self): return SimpleNamespace(data=[
            {"draft_id": DRAFT, "workspace_id": WS, "version_number": 1, "content": "old"},
            {"draft_id": DRAFT, "workspace_id": WS, "version_number": 2, "content": "new"},
        ])
    class Client:
        def table(self, table): calls.append(("table", table)); return Query()
    monkeypatch.setattr(service, "get_supabase_client", lambda: Client())
    rows = service.list_versions(workspace_id=UUID(WS), draft_id=UUID(DRAFT), limit=5, before_version=3)
    assert len(rows) == 2 and ("range", 0, 4) in calls
    assert ("lt", "version_number", 3) in calls
    result = service.compare_versions(workspace_id=UUID(WS), draft_id=UUID(DRAFT), first=1, second=2)
    assert result["from_version"]["content"] == "old"
    assert ("eq", "workspace_id", WS) in calls and ("eq", "draft_id", DRAFT) in calls
    with pytest.raises(ValueError):
        service.list_versions(workspace_id=UUID(WS), draft_id=UUID(DRAFT), limit=101)


def test_version_cursor_excludes_versions_inserted_between_pages(monkeypatch):
    calls = []
    stored_versions = [8, 7, 6, 5, 4, 3, 2, 1]

    class Query:
        def __init__(self):
            self.cursor = None
        def select(self, *_): return self
        def eq(self, *_): return self
        def lt(self, _key, value):
            self.cursor = value
            calls.append(value)
            return self
        def order(self, *_args, **_kwargs): return self
        def range(self, *_): return self
        def execute(self):
            eligible = [version for version in stored_versions if self.cursor is None or version < self.cursor]
            return SimpleNamespace(data=[{"version_number": value} for value in eligible[:3]])

    class Client:
        def table(self, *_): return Query()

    monkeypatch.setattr(service, "get_supabase_client", lambda: Client())
    first = service.list_versions(workspace_id=UUID(WS), draft_id=UUID(DRAFT), limit=3)
    stored_versions.insert(0, 9)  # A concurrent newest version must not shift the next page.
    second = service.list_versions(workspace_id=UUID(WS), draft_id=UUID(DRAFT), limit=3,
        before_version=min(row["version_number"] for row in first))
    assert [row["version_number"] for row in first] == [8, 7, 6]
    assert [row["version_number"] for row in second] == [5, 4, 3]
    assert calls == [6]


def test_version_history_api_returns_next_version_cursor(client, monkeypatch):
    monkeypatch.setattr(service, "get_draft", lambda **_: saved_row())
    calls = []
    monkeypatch.setattr(service, "list_versions", lambda **kwargs: calls.append(kwargs) or [
        {"version_number": 5}, {"version_number": 4},
    ])
    response = client.get(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/versions?limit=2&before_version=7")
    assert response.status_code == 200
    assert response.json()["next_before_version"] == 4
    assert calls[0]["before_version"] == 7


@pytest.mark.parametrize("before_version", ["0", "-1"])
def test_version_history_api_rejects_invalid_cursor_at_request_boundary(client, monkeypatch, before_version):
    monkeypatch.setattr(service, "get_draft", lambda **_: pytest.fail("invalid cursor must fail request validation"))
    response = client.get(
        f"/api/v1/workspaces/{WS}/drafts/{DRAFT}/versions?before_version={before_version}"
    )
    assert response.status_code == 422


def test_compare_missing_version_is_not_found(monkeypatch):
    class Query:
        def select(self, *_): return self
        def eq(self, *_): return self
        def in_(self, *_): return self
        def execute(self): return SimpleNamespace(data=[])
    class Client:
        def table(self, *_): return Query()
    monkeypatch.setattr(service, "get_supabase_client", lambda: Client())
    with pytest.raises(LookupError):
        service.compare_versions(workspace_id=UUID(WS), draft_id=UUID(DRAFT), first=1, second=2)


def test_create_and_update_each_use_one_atomic_rpc(monkeypatch):
    calls = []
    class RPC:
        def __init__(self, name, params):
            calls.append((name, params))
        def execute(self):
            return SimpleNamespace(data={"id": DRAFT, "content_revision": 2})
    class Client:
        def rpc(self, name, params): return RPC(name, params)
    monkeypatch.setattr(service, "get_supabase_client", lambda: Client())
    service.create_draft(workspace_id=UUID(WS), actor_id=UUID(USER), platform="instagram", content=CONTENT)
    service.update_draft(workspace_id=UUID(WS), draft_id=UUID(DRAFT), actor_id=UUID(USER),
        content=CONTENT, change_type="edit", expected_revision=1)
    assert [name for name, _params in calls] == ["create_draft_with_version", "update_draft_content_version"]
    assert calls[1][1]["p_expected_revision"] == 1


def test_discard_uses_existing_transition(client, monkeypatch):
    calls = []
    monkeypatch.setattr(api, "transition_draft_status", lambda *args, **kw: calls.append(kw) or {"to_status": "discarded"})
    monkeypatch.setattr("app.db.supabase_client.get_supabase_client", lambda: object())
    response = client.delete(f"/api/v1/workspaces/{WS}/drafts/{DRAFT}")
    assert response.status_code == 200
    assert calls[0]["to_status"] == "discarded"
    assert calls[0]["draft_id"] == UUID(DRAFT)
