from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import post_metric_history as routes
from app.core import auth
from app.services.metric_history import present_snapshot

WS = "11111111-1111-1111-1111-111111111111"
OTHER_WS = "22222222-2222-2222-2222-222222222222"
POST = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER_POST = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
BASE = datetime(2026, 1, 1, tzinfo=UTC)


def snapshot(post, day, views=0, likes=None, status="success", metadata=True):
    values = {
        "views": views,
        "likes": likes,
        "comments": None,
        "shares": None,
        "reach": None,
        "impressions": None,
    }
    return {
        "post_id": post,
        "recorded_at": (BASE + timedelta(days=day)).isoformat(),
        **{key: value or 0 for key, value in values.items()},
        "metric_snapshot": (
            {
                "status": status,
                "values": values,
                "availability": {
                    key: "available" if value is not None else "unavailable"
                    for key, value in values.items()
                },
            }
            if metadata
            else None
        ),
    }


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters = []
        self.sort = None
        self.desc = False
        self.size = None
        self.fields = ""
        self.embedded_end = None
        self.embedded_sort = False
        self.embedded_limit = None
        self.not_ = self

    def select(self, fields):
        self.fields = fields
        return self

    def eq(self, key, value):
        if key in {"social_accounts.workspace_id", "posts.social_accounts.workspace_id"}:

            def belongs(row):
                post = (
                    row
                    if self.table == "posts"
                    else next(
                        (p for p in self.db.tables["posts"] if p["id"] == row["post_id"]), None
                    )
                )
                return post is not None and any(
                    account["id"] == post["social_account_id"] and account["workspace_id"] == value
                    for account in self.db.tables["social_accounts"]
                )

            self.filters.append(belongs)
        else:
            self.filters.append(lambda row: row.get(key) == value)
        return self

    def in_(self, key, values):
        self.filters.append(lambda row: row.get(key) in values)
        return self

    def is_(self, key, value):
        assert value == "null"
        self.filters.append(lambda row: row.get(key) is not None)
        return self

    def gt(self, key, value):
        self.filters.append(lambda row: row.get(key) is not None and row[key] > value)
        return self

    def lt(self, key, value):
        self.filters.append(lambda row: row.get(key) is not None and row[key] < value)
        return self

    def gte(self, key, value):
        self.filters.append(lambda row: row.get(key) is not None and row[key] >= value)
        return self

    def lte(self, key, value):
        if key == "post_metrics.recorded_at":
            self.embedded_end = value
            return self
        self.filters.append(lambda row: row.get(key) is not None and row[key] <= value)
        return self

    def order(self, key, desc=False, foreign_table=None):
        if foreign_table == "post_metrics":
            assert key == "recorded_at"
            self.embedded_sort = desc
        else:
            self.sort, self.desc = key, desc
        return self

    def limit(self, size, foreign_table=None):
        if foreign_table == "post_metrics":
            self.embedded_limit = size
        else:
            self.size = size
        return self

    def execute(self):
        if self.db.broken:
            raise RuntimeError("private database details")
        rows = [row for row in self.db.tables[self.table] if all(f(row) for f in self.filters)]
        if self.sort:
            rows.sort(key=lambda row: row[self.sort], reverse=self.desc)
        # The server can cap responses below the requested page size.
        if self.size is not None:
            rows = rows[: min(self.size, 2)]
        self.db.queries.append((self.table, self.fields))
        if self.table == "posts" and ",post_metrics(" in self.fields:
            assert self.embedded_sort and self.embedded_limit == 1
            rows = [
                {**row, "post_metrics": sorted(
                    (m for m in self.db.tables["post_metrics"]
                     if m["post_id"] == row["id"] and m["recorded_at"] <= self.embedded_end),
                    key=lambda m: m["recorded_at"], reverse=True,
                )[:self.embedded_limit]}
                for row in rows
            ]
        if self.table == "posts" and self.db.move_account_after_post_read:
            self.db.move_account_after_post_read = False
            self.db.tables["social_accounts"][0]["workspace_id"] = OTHER_WS
        return SimpleNamespace(data=rows)


class Database:
    broken = False

    def __init__(self):
        self.move_account_after_post_read = False
        self.queries = []
        self.tables = {
            "social_accounts": [
                {"id": "account-a", "workspace_id": WS, "platform": "youtube"},
                {"id": "account-b", "workspace_id": OTHER_WS, "platform": "youtube"},
            ],
            "posts": [
                {
                    "id": POST,
                    "social_account_id": "account-a",
                    "post_type": "video",
                    "status": "published",
                    "published_at": BASE.isoformat(),
                },
                {
                    "id": OTHER_POST,
                    "social_account_id": "account-b",
                    "post_type": "video",
                    "status": "published",
                    "published_at": BASE.isoformat(),
                },
            ],
            "post_metrics": [
                snapshot(POST, 3, 30),
                snapshot(POST, 1, 0, 2),
                snapshot(POST, 2, 10),
                snapshot(OTHER_POST, 1, 999),
            ],
        }

    def table(self, name):
        return Query(self, name)


@pytest.fixture
def setup(monkeypatch):
    db = Database()
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "user-a"}

    async def member(user_id, workspace_id):
        return user_id == "user-a" and workspace_id == WS

    monkeypatch.setattr(auth, "verify_workspace_membership", member)
    monkeypatch.setattr(routes, "get_supabase_client", lambda: db)
    return TestClient(app), db


def path(post=POST, workspace=WS, suffix="history"):
    return f"/workspaces/{workspace}/posts/{post}/metrics/{suffix}"


def test_history_is_chronological_and_cursor_pages_respect_server_caps(setup):
    client, _ = setup
    first = client.get(path(), params={"limit": 2})
    assert first.status_code == 200
    body = first.json()
    assert [s["values"]["views"] for s in body["snapshots"]] == [0, 10]
    assert body["snapshots"][0]["availability"]["views"] == "available"
    second = client.get(path(), params={"limit": 2, "after": body["next_after"]}).json()
    assert [s["values"]["views"] for s in second["snapshots"]] == [30]
    assert second["next_after"] is None


def test_history_filters_and_empty_history(setup):
    client, db = setup
    result = client.get(
        path(),
        params={
            "start": (BASE + timedelta(days=2)).isoformat(),
            "end": (BASE + timedelta(days=2)).isoformat(),
        },
    )
    assert [s["values"]["views"] for s in result.json()["snapshots"]] == [10]
    db.tables["post_metrics"] = []
    assert client.get(path()).json()["snapshots"] == []
    comparison = client.get(path(suffix="comparison")).json()
    assert comparison["latest"] is None and comparison["baseline"] is None
    assert comparison["metrics"]["views"]["status"] == "unavailable"


def test_workspace_membership_and_post_ownership_are_enforced(setup):
    client, _ = setup
    assert client.get(path(workspace=OTHER_WS)).status_code == 403
    assert client.get(path(post=OTHER_POST)).status_code == 404
    assert client.get(path(post=OTHER_POST, suffix="comparison")).status_code == 404
    assert client.get(path(post="cccccccc-cccc-cccc-cccc-cccccccccccc")).status_code == 404
    app = FastAPI()
    app.include_router(routes.router)
    assert TestClient(app).get(path()).status_code == 401


def test_previous_comparison_measured_zero_and_unavailable(setup):
    client, _ = setup
    result = client.get(
        path(suffix="comparison"),
        params={"against": "previous", "previous_at": (BASE + timedelta(days=1)).isoformat()},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["metrics"]["views"] == {
        "status": "ok",
        "current": 30,
        "reference": 0,
        "change": 30,
        "percent_change": None,
    }
    assert body["metrics"]["likes"]["status"] == "unavailable"
    assert body["metrics"]["likes"]["change"] is None
    latest_previous = client.get(path(suffix="comparison"), params={"against": "previous"}).json()
    assert latest_previous["metrics"]["views"]["percent_change"] == 200


def test_provider_errors_and_legacy_rows_are_never_measured(setup):
    client, db = setup
    db.tables["post_metrics"] = [
        snapshot(POST, 1, 99, metadata=False),
        snapshot(POST, 2, 55, status="provider_error"),
    ]
    body = client.get(path()).json()["snapshots"]
    assert body[0]["status"] == "unknown"
    assert body[0]["values"]["views"] is None and body[0]["availability"]["views"] == "unknown"
    assert body[1]["status"] == "provider_error" and body[1]["values"]["views"] is None
    comparison = client.get(path(suffix="comparison"), params={"against": "previous"}).json()
    assert comparison["metrics"]["views"]["change"] is None
    malformed = snapshot(POST, 3, 50)
    malformed["metric_snapshot"]["status"] = "unexpected"
    assert present_snapshot(malformed)["values"]["views"] is None


def test_baseline_uses_only_same_account_group_and_excludes_target(setup):
    client, db = setup
    for i, views in enumerate((10, 20, 30)):
        peer = f"peer-{i}"
        db.tables["posts"].append(
            {
                "id": peer,
                "social_account_id": "account-a",
                "post_type": "video",
                "status": "published",
                "published_at": BASE.isoformat(),
            }
        )
        db.tables["post_metrics"].append(snapshot(peer, 1, views))
    db.queries.clear()
    db.tables["post_metrics"].append(snapshot("peer-0", 8, 999))
    body = client.get(path(suffix="comparison")).json()
    assert sum(table == "post_metrics" for table, _ in db.queries) == 1
    assert any(",post_metrics(" in fields for table, fields in db.queries if table == "posts")
    assert body["baseline"]["sample_size"] == 3
    assert body["baseline"]["metrics"]["views"]["mean"] == 20
    assert body["metrics"]["views"]["change"] == 10
    assert body["metrics"]["views"]["percent_change"] == 50
    assert body["metrics"]["likes"]["status"] == "unavailable"
    db.tables["posts"] = db.tables["posts"][:2]
    assert client.get(path(suffix="comparison")).json()["baseline"]["status"] == "insufficient_data"


@pytest.mark.parametrize(
    ("suffix", "params"),
    [
        ("history", {"limit": 0}),
        ("history", {"limit": 101}),
        ("history", {"start": "2026-01-03T00:00:00Z", "end": "2026-01-01T00:00:00Z"}),
        ("history", {"after": "2026-01-01T00:00:00"}),
        ("comparison", {"against": "bad"}),
        ("comparison", {"previous_at": "2026-01-01T00:00:00Z"}),
        ("comparison", {"against": "previous", "previous_at": "2026-01-05T00:00:00Z"}),
        ("comparison", {"against": "previous", "previous_at": "2026-01-02T12:00:00Z"}),
    ],
)
def test_invalid_parameters_rejected(setup, suffix, params):
    client, _ = setup
    assert client.get(path(suffix=suffix), params=params).status_code == 422


def test_invalid_uuid_and_database_errors_are_sanitized(setup):
    client, db = setup
    assert client.get(path(post="invalid")).status_code == 422
    db.broken = True
    for suffix in ("history", "comparison"):
        response = client.get(path(suffix=suffix))
        assert response.status_code == 503
        assert "private database details" not in response.text


def test_membership_outage_returns_503_without_reading_metrics(setup, monkeypatch):
    client, _ = setup

    async def unavailable(*_args):
        raise auth.WorkspaceMembershipCheckError

    monkeypatch.setattr(auth, "verify_workspace_membership", unavailable)
    assert client.get(path()).status_code == 503


def test_metric_read_rechecks_workspace_in_query_after_account_moves(setup):
    client, db = setup
    db.move_account_after_post_read = True
    response = client.get(path())
    assert response.status_code == 200
    assert response.json()["snapshots"] == []


def test_malformed_metadata_and_legacy_values_remain_unknown():
    row = {"recorded_at": BASE.isoformat(), "views": "invalid", "metric_snapshot": {"status": []}}
    result = present_snapshot(row)
    assert result["status"] == "unknown"
    assert result["values"]["views"] is None
    assert result["availability"]["views"] == "unknown"


def test_comparison_uses_seeded_baseline_fixture_values(setup):
    import json
    from pathlib import Path

    from app.analytics.metric_snapshot import build_metric_snapshot

    client, db = setup
    root = Path(__file__).resolve().parents[2]
    fixture = json.loads((root / "fixtures/analytics/baselines_comparable_groups.json").read_text(encoding="utf-8-sig"))
    db.tables["social_accounts"][0]["platform"] = "instagram"
    db.tables["posts"] = [p for p in db.tables["posts"] if p["id"] != POST]
    db.tables["post_metrics"] = [m for m in db.tables["post_metrics"] if m["post_id"] != POST]
    for index, seed in enumerate(fixture["posts"]):
        post_id = f"seed-{index}"
        published = datetime.fromisoformat(seed["published_at"]).replace(tzinfo=UTC)
        db.tables["posts"].append({
            "id": post_id, "social_account_id": "account-a", "post_type": seed["format"],
            "status": "published", "published_at": published.isoformat(),
        })
        row = snapshot(post_id, 1, seed["views"])
        row["recorded_at"] = (published + timedelta(hours=1)).isoformat()
        row["metric_snapshot"] = build_metric_snapshot({"views": seed["views"]})
        db.tables["post_metrics"].append(row)
    db.tables["posts"].append({
        "id": POST, "social_account_id": "account-a", "post_type": "image",
        "status": "published", "published_at": "2026-12-10T09:00:00+00:00",
    })
    row = snapshot(POST, 1, 60)
    row["recorded_at"] = "2026-12-11T00:00:00+00:00"
    db.tables["post_metrics"].append(row)
    result = client.get(path(suffix="comparison")).json()
    expected = fixture["expected_views_baseline"]
    assert result["baseline"]["sample_size"] == expected["sample_size"]
    assert result["baseline"]["metrics"]["views"]["mean"] == expected["mean"]
    assert result["metrics"]["views"]["change"] == 60 - expected["mean"]
