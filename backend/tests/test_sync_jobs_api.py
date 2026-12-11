from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import sync_jobs as sync_jobs_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.main import app

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"
JOB_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
JOB_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
ACCOUNT = "cccccccc-cccc-cccc-cccc-cccccccccccc"

EXPECTED_FIELDS = {
    "id",
    "workspace_id",
    "social_account_id",
    "platform",
    "status",
    "attempts",
    "scheduled_at",
    "started_at",
    "finished_at",
    "error_code",
    "posts_synced",
    "metrics_synced",
}


def _row(job_id, workspace_id, **overrides):
    row = {
        "id": job_id,
        "workspace_id": workspace_id,
        "social_account_id": ACCOUNT,
        "platform": "youtube",
        "status": "succeeded",
        "attempts": 2,
        "scheduled_at": "2026-12-11T06:00:00+00:00",
        "started_at": "2026-12-11T06:00:02+00:00",
        "finished_at": "2026-12-11T06:03:41+00:00",
        "error_code": None,
        "posts_synced": 50,
        "metrics_synced": 48,
    }
    row.update(overrides)
    return row


class _Query:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}
        self.orders = []
        self.window = None

    def select(self, _columns):
        return self

    def order(self, column, desc=False):
        self.orders.append((column, desc))
        return self

    def range(self, start, end):
        # Inclusive on both ends, like PostgREST.
        self.window = (start, end)
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def limit(self, _n):
        return self

    def execute(self):
        data = [r for r in self.rows if all(r.get(k) == v for k, v in self.filters.items())]
        # Stable multi-key sort: apply the least significant key first.
        for column, desc in reversed(self.orders):
            data.sort(key=lambda r, c=column: r.get(c), reverse=desc)
        if self.window is not None:
            start, end = self.window
            data = data[start : end + 1]
        return SimpleNamespace(data=data)


class _Client:
    def __init__(self, rows):
        self.rows = rows

    def table(self, _name):
        return _Query(self.rows)


@pytest.fixture
def client(monkeypatch):
    rows = [_row(JOB_A, WS_A), _row(JOB_B, WS_B, status="failed", error_code="rate_limited")]

    async def fake_verify(user_id, workspace_id):
        # The caller belongs to workspace A only.
        return workspace_id == WS_A

    app.dependency_overrides[get_current_user] = lambda: {"id": "user-1"}
    monkeypatch.setattr(auth_module, "verify_workspace_membership", fake_verify)
    monkeypatch.setattr(sync_jobs_api, "get_supabase_client", lambda: _Client(rows))
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_member_can_read_own_workspace_job(client):
    response = client.get(f"/api/v1/workspaces/{WS_A}/sync-jobs/{JOB_A}")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == EXPECTED_FIELDS
    assert body["id"] == JOB_A and body["workspace_id"] == WS_A
    assert body["status"] == "succeeded" and body["posts_synced"] == 50


def test_job_of_another_workspace_is_not_found_through_own_workspace(client):
    response = client.get(f"/api/v1/workspaces/{WS_A}/sync-jobs/{JOB_B}")

    assert response.status_code == 404
    assert "rate_limited" not in response.text


def test_non_member_cannot_read_another_workspaces_job(client):
    response = client.get(f"/api/v1/workspaces/{WS_B}/sync-jobs/{JOB_B}")

    assert response.status_code == 403


def test_unknown_job_is_not_found(client):
    response = client.get(
        f"/api/v1/workspaces/{WS_A}/sync-jobs/{'dddddddd-dddd-dddd-dddd-dddddddddddd'}"
    )

    assert response.status_code == 404


def test_unauthenticated_request_is_rejected(client):
    app.dependency_overrides.clear()

    response = client.get(f"/api/v1/workspaces/{WS_A}/sync-jobs/{JOB_A}")

    assert response.status_code == 401


def test_invalid_job_id_is_a_validation_error(client):
    response = client.get(f"/api/v1/workspaces/{WS_A}/sync-jobs/not-a-uuid")

    assert response.status_code == 422


def test_database_failure_returns_generic_503(client, monkeypatch):
    def broken():
        raise RuntimeError("service key sb_secret_123 is wrong")

    monkeypatch.setattr(sync_jobs_api, "get_supabase_client", broken)

    response = client.get(f"/api/v1/workspaces/{WS_A}/sync-jobs/{JOB_A}")

    assert response.status_code == 503
    assert "sb_secret_123" not in response.text


# --- listing --------------------------------------------------------------------


def _job_id(n):
    return f"{n:08d}-0000-0000-0000-000000000000"


def _listed_row(n, workspace_id):
    # Extra internal columns must never reach the response.
    return _row(
        _job_id(n),
        workspace_id,
        created_at=f"2026-12-11T06:{n:02d}:00+00:00",
        lease_owner="secret-owner-token",
        lease_expires_at="2026-12-11T07:00:00+00:00",
        snapshot_at="2026-12-11T06:00:00+00:00",
    )


@pytest.fixture
def list_client(monkeypatch):
    # Workspace A: jobs 1-5 (job 5 newest). Workspace B: jobs 11-12.
    rows = [_listed_row(n, WS_A) for n in range(1, 6)] + [_listed_row(n, WS_B) for n in (11, 12)]

    async def fake_verify(user_id, workspace_id):
        return workspace_id == WS_A

    app.dependency_overrides[get_current_user] = lambda: {"id": "user-1"}
    monkeypatch.setattr(auth_module, "verify_workspace_membership", fake_verify)
    monkeypatch.setattr(sync_jobs_api, "get_supabase_client", lambda: _Client(rows))
    yield TestClient(app)
    app.dependency_overrides.clear()


def _list(client, workspace_id=WS_A, **params):
    return client.get(f"/api/v1/workspaces/{workspace_id}/sync-jobs", params=params)


def test_list_returns_only_the_requested_workspaces_jobs_newest_first(list_client):
    response = _list(list_client)

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["items"]] == [_job_id(n) for n in (5, 4, 3, 2, 1)]
    assert {item["workspace_id"] for item in body["items"]} == {WS_A}
    assert _job_id(11) not in response.text and _job_id(12) not in response.text
    assert body["limit"] == 20 and body["offset"] == 0 and body["has_more"] is False


def test_list_returns_only_safe_fields(list_client):
    response = _list(list_client)

    for item in response.json()["items"]:
        assert set(item) == EXPECTED_FIELDS
    assert "secret-owner-token" not in response.text
    assert "lease_" not in response.text and "snapshot_at" not in response.text


def test_list_pages_without_overlap_or_gaps(list_client):
    first = _list(list_client, limit=2, offset=0).json()
    second = _list(list_client, limit=2, offset=2).json()
    third = _list(list_client, limit=2, offset=4).json()

    assert [i["id"] for i in first["items"]] == [_job_id(5), _job_id(4)]
    assert [i["id"] for i in second["items"]] == [_job_id(3), _job_id(2)]
    assert [i["id"] for i in third["items"]] == [_job_id(1)]
    assert (first["has_more"], second["has_more"], third["has_more"]) == (True, True, False)
    assert (first["limit"], second["offset"]) == (2, 2)


def test_list_has_more_is_false_when_the_last_page_is_exactly_full(list_client):
    body = _list(list_client, limit=5).json()

    assert len(body["items"]) == 5 and body["has_more"] is False


def test_list_past_the_end_is_empty(list_client):
    body = _list(list_client, limit=2, offset=50).json()

    assert body["items"] == [] and body["has_more"] is False


def test_list_of_a_workspace_without_jobs_is_empty(list_client, monkeypatch):
    monkeypatch.setattr(sync_jobs_api, "get_supabase_client", lambda: _Client([]))

    body = _list(list_client).json()

    assert body["items"] == [] and body["has_more"] is False


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": -1},
        {"offset": -1},
        {"offset": 10_001},
        {"limit": "x"},
    ],
)
def test_list_rejects_out_of_range_paging(list_client, params):
    assert _list(list_client, **params).status_code == 422


def test_list_accepts_the_maximum_limit(list_client):
    assert _list(list_client, limit=100).status_code == 200


def test_non_member_cannot_list_another_workspaces_jobs(list_client):
    response = _list(list_client, workspace_id=WS_B)

    assert response.status_code == 403
    assert _job_id(11) not in response.text


def test_list_requires_authentication(list_client):
    app.dependency_overrides.clear()

    assert _list(list_client).status_code == 401


def test_list_rejects_an_invalid_workspace_id(list_client):
    response = list_client.get("/api/v1/workspaces/not-a-uuid/sync-jobs")

    assert response.status_code == 422


def test_list_database_failure_returns_generic_503(list_client, monkeypatch):
    def broken():
        raise RuntimeError("service key sb_secret_123 is wrong")

    monkeypatch.setattr(sync_jobs_api, "get_supabase_client", broken)

    response = _list(list_client)

    assert response.status_code == 503
    assert "sb_secret_123" not in response.text
