"""API tests for GET /workspaces/{workspace_id}/dashboard/overview."""

from __future__ import annotations

import copy
import json
from datetime import UTC, date
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from metric_fixture_helpers import measured_snapshot
from postgrest.exceptions import APIError

from app.analytics.dashboard_overview import (
    DEFAULT_GRANULARITY,
    calculate_dashboard_overview,
)
from app.analytics.posting_time_analysis import (
    DENOMINATOR_SOURCES,
    REASON_NO_ELIGIBLE_POSTS,
    REASON_NO_PLATFORM_SUFFICIENT,
    REASON_NO_POSTS,
    REASON_NO_USABLE_DENOMINATOR,
    REASON_NO_VALID_SNAPSHOTS,
    STATUS_INSUFFICIENT,
    STATUS_OK,
)
from app.api.v1 import dashboard as dashboard_module
from app.core.auth import require_workspace
from app.main import app

FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "analytics"
    / "dashboard_supabase_workspace.json"
)
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

INSIGHTS_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "analytics"
    / "dashboard_insights_sentiment.json"
)
INSIGHTS_FIXTURE = json.loads(
    INSIGHTS_FIXTURE_PATH.read_text(encoding="utf-8")
)

WORKSPACE_ID = FIXTURE["workspace_id"]
OTHER_WORKSPACE_ID = FIXTURE["other_workspace_id"]
ACCOUNT_IG = "aaaaaaaa-aaaa-4aaa-8aaa-000000000001"
ACCOUNT_LI = "aaaaaaaa-aaaa-4aaa-8aaa-000000000002"
ACCOUNT_OTHER = "aaaaaaaa-aaaa-4aaa-8aaa-000000000003"

PERIOD = {"period_start": "2026-03-01", "period_end": "2026-03-14", "timezone": "UTC"}
METRIC_NAMES = ["views", "reach", "impressions", "likes", "comments", "shares"]
PAGE_LIMIT = 1000


# --------------------------------------------------------------------------
# Fake Supabase client (PostgREST-like: filters, ordering, ranges, 1000-row cap)
# --------------------------------------------------------------------------

_MISSING = object()


def _lookup(row: dict, column: str):
    value = row
    for part in column.split("."):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


class FakeQuery:
    def __init__(self, table: str, rows: list[dict], log: list[tuple[str, int]]):
        self._table = table
        self._rows = rows
        self._log = log
        self._filters = []
        self._order: tuple[str, bool] | None = None
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, column, value):
        def check(row):
            found = _lookup(row, column)
            return found is not _MISSING and str(found) == str(value)

        self._filters.append(check)
        return self

    def in_(self, column, values):
        allowed = {str(value) for value in values}

        def check(row):
            found = _lookup(row, column)
            return found is not _MISSING and str(found) in allowed

        self._filters.append(check)
        return self

    def order(self, column, desc=False, **kwargs):
        self._order = (column, bool(desc))
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def limit(self, count):
        self._limit = count
        return self

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self

    def execute(self):
        rows = [row for row in self._rows if all(check(row) for check in self._filters)]

        if self._order is not None:
            column, desc = self._order
            rows.sort(key=lambda row: str(_lookup(row, column)), reverse=desc)

        if self._range is not None:
            start, end = self._range
            rows = rows[start : end + 1]
        else:
            rows = rows[: min(self._limit or PAGE_LIMIT, PAGE_LIMIT)]

        rows = rows[:PAGE_LIMIT]
        self._log.append((self._table, len(rows)))
        return SimpleNamespace(data=copy.deepcopy(rows), count=len(rows))



class FakeSupabase:
    def __init__(
        self,
        accounts: list[dict],
        posts: list[dict],
        feedback: list[dict] | None = None,
        sentiments: list[dict] | None = None,
    ):
        self.accounts = accounts
        self.posts = posts
        self.feedback = feedback or []
        self.sentiments = sentiments or []
        self.executions: list[tuple[str, int]] = []

    def table(self, name: str):
        rows_by_table = {
            "social_accounts": self.accounts,
            "posts": self.posts,
            "feedback": self.feedback,
            "sentiment_results": self.sentiments,
        }
        rows = rows_by_table.get(name, [])
        return FakeQuery(name, rows, self.executions)

    def executions_for(self, kind: str) -> list[tuple[str, int]]:
        table_names = {
            "account": "social_accounts",
            "post": "posts",
            "feedback": "feedback",
            "sentiment": "sentiment_results",
            "sentiment_results": "sentiment_results",
        }

        table_name = table_names.get(kind, kind)

        return [
            item for item in self.executions
            if item[0] == table_name
        ]


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def client():
    def _allow(workspace_id: UUID) -> UUID:
        return workspace_id

    app.dependency_overrides[require_workspace] = _allow
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeSupabase(
        accounts=copy.deepcopy(FIXTURE["social_accounts"]),
        posts=copy.deepcopy(FIXTURE["posts"]),
    )
    monkeypatch.setattr(dashboard_module, "get_supabase_client", lambda: db)
    return db


def overview_url(workspace_id: str = WORKSPACE_ID) -> str:
    return app.url_path_for("get_dashboard_overview", workspace_id=workspace_id)


def get_overview(client: TestClient, workspace_id: str = WORKSPACE_ID, **params):
    return client.get(overview_url(workspace_id), params=params)


def platform_by_name(body: dict, name: str) -> dict:
    return next(item for item in body["platforms"] if item["platform"] == name)


def groups_by_source(groups: list[dict]) -> dict[str, dict]:
    return {group["denominator_source"]: group for group in groups}


def patch_loaders(monkeypatch, accounts: dict[str, str], posts: list):
    calls = {"accounts": 0, "posts": []}

    def fake_accounts(client, workspace_id):
        calls["accounts"] += 1
        return dict(accounts)

    def fake_posts(client, account_ids):
        calls["posts"].append(list(account_ids))
        return copy.deepcopy(posts)

    db = FakeSupabase(accounts=[], posts=[])
    monkeypatch.setattr(dashboard_module, "get_supabase_client", lambda: db)
    monkeypatch.setattr(dashboard_module, "_load_dashboard_accounts", fake_accounts)
    monkeypatch.setattr(dashboard_module, "_load_posts", fake_posts)
    return calls


def make_post(post_id, account_id, published_at, snapshots, status="published"):
    return {
        "id": post_id,
        "social_account_id": account_id,
        "status": status,
        "published_at": published_at,
        "post_metrics": snapshots,
    }


def snapshot(recorded_at, **metrics):
    return measured_snapshot({"recorded_at": recorded_at, **metrics})


# --------------------------------------------------------------------------
# Authentication and workspace membership
# --------------------------------------------------------------------------


class TestAuthentication:
    def test_requires_authentication(self, monkeypatch):
        app.dependency_overrides.clear()
        calls = patch_loaders(monkeypatch, {}, [])

        response = TestClient(app).get(overview_url(), params=PERIOD)

        assert response.status_code in (401, 403)
        assert calls["accounts"] == 0

    def test_non_member_is_rejected_before_any_data_access(self, monkeypatch):
        def _deny(workspace_id: UUID):
            raise HTTPException(status_code=403, detail="Not a workspace member.")

        app.dependency_overrides[require_workspace] = _deny
        calls = patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, [])

        try:
            response = TestClient(app).get(overview_url(), params=PERIOD)
        finally:
            app.dependency_overrides.clear()

        assert response.status_code == 403
        assert calls["accounts"] == 0
        assert calls["posts"] == []

    def test_malformed_workspace_id_is_rejected(self, client):
        prefix = overview_url().rsplit("/workspaces/", 1)[0]
        response = client.get(f"{prefix}/workspaces/not-a-uuid/dashboard/overview")

        assert response.status_code == 422


# --------------------------------------------------------------------------
# Workspace data isolation
# --------------------------------------------------------------------------


class TestWorkspaceIsolation:
    def test_other_workspace_posts_never_included(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()

        assert {item["platform"] for item in body["platforms"]} == {"instagram", "linkedin"}
        instagram = platform_by_name(body, "instagram")
        assert instagram["totals"]["views"]["total"] == 6400
        assert instagram["totals"]["views"]["total"] != 999999 + 6400

    def test_only_this_workspaces_accounts_are_queried_for_posts(
        self, client, fake_db, monkeypatch
    ):
        seen = []
        original = dashboard_module._load_posts

        def spy(client_, account_ids):
            seen.append(set(account_ids))
            return original(client_, account_ids)

        monkeypatch.setattr(dashboard_module, "_load_posts", spy)

        get_overview(client, **PERIOD)

        assert seen == [{ACCOUNT_IG, ACCOUNT_LI}]

    def test_other_workspace_sees_only_its_own_data(self, client, fake_db):
        response = get_overview(client, OTHER_WORKSPACE_ID, **PERIOD)
        body = response.json()

        assert response.status_code == 200
        assert body["workspace_id"] == OTHER_WORKSPACE_ID
        assert [item["platform"] for item in body["platforms"]] == ["instagram"]
        instagram = body["platforms"][0]
        assert instagram["published_posts"] == 1
        assert instagram["totals"]["views"]["total"] == 999999

    def test_posts_outside_selected_accounts_are_dropped(self, client, monkeypatch):
        posts = [
            make_post(
                "mine",
                ACCOUNT_IG,
                "2026-03-03T10:00:00+00:00",
                [snapshot("2026-03-04T00:00:00+00:00", views=100, likes=10, comments=0, shares=0)],
            ),
            make_post(
                "foreign",
                ACCOUNT_OTHER,
                "2026-03-03T10:00:00+00:00",
                [
                    snapshot(
                        "2026-03-04T00:00:00+00:00", views=5000, likes=500, comments=0, shares=0
                    )
                ],
            ),
            make_post("no-account", None, "2026-03-03T10:00:00+00:00", []),
            "not-a-dict",
            None,
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)

        body = get_overview(client, **PERIOD).json()

        assert body["overview"]["published_posts"] == 1
        assert platform_by_name(body, "instagram")["totals"]["views"]["total"] == 100


# --------------------------------------------------------------------------
# Date, timezone and parameter validation
# --------------------------------------------------------------------------


class TestValidation:
    def test_period_start_after_end_is_422(self, client, fake_db):
        response = get_overview(client, period_start="2026-03-14", period_end="2026-03-01")

        assert response.status_code == 422
        assert "period_start" in response.json()["detail"]

    def test_same_day_period_is_valid(self, client, fake_db):
        response = get_overview(client, period_start="2026-03-04", period_end="2026-03-04")

        assert response.status_code == 200
        assert response.json()["period_start"] == "2026-03-04"
        assert response.json()["period_end"] == "2026-03-04"

    @pytest.mark.parametrize("field", ["period_start", "period_end"])
    @pytest.mark.parametrize("value", ["2026-13-01", "2026-02-30", "not-a-date", "03/04/2026"])
    def test_malformed_dates_are_422(self, client, fake_db, field, value):
        assert get_overview(client, **{field: value}).status_code == 422

    def test_unknown_timezone_is_422(self, client, fake_db):
        assert get_overview(client, timezone="Mars/Olympus_Mons").status_code == 422

    def test_overlong_timezone_is_422(self, client, fake_db):
        assert get_overview(client, timezone="A" * 65).status_code == 422

    def test_overlong_platform_is_422(self, client, fake_db):
        assert get_overview(client, platform="x" * 65).status_code == 422

    def test_blank_platform_is_422(self, client, fake_db):
        response = get_overview(client, platform="   ")

        assert response.status_code == 422
        assert response.json()["detail"] == "platform must not be blank."

    def test_validation_failures_do_not_touch_supabase(self, client, monkeypatch):
        calls = patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, [])

        get_overview(client, period_start="2026-03-14", period_end="2026-03-01")
        get_overview(client, timezone="Nowhere/Land")
        get_overview(client, platform=" ")

        assert calls["accounts"] == 0

    def test_timezone_changes_local_dates(self, client, fake_db):
        utc_body = get_overview(client, **{**PERIOD, "timezone": "UTC"}).json()
        ist_body = get_overview(client, **{**PERIOD, "timezone": "Asia/Kolkata"}).json()

        utc_trend = platform_by_name(utc_body, "instagram")["trend"]
        ist_trend = platform_by_name(ist_body, "instagram")["trend"]

        assert ist_body["timezone"] == "Asia/Kolkata"
        assert [bucket["published_posts"] for bucket in utc_trend] == [0, 4, 3]
        assert [bucket["published_posts"] for bucket in ist_trend] == [1, 4, 2]

    def test_default_timezone_is_echoed(self, client, fake_db):
        body = get_overview(client, **{k: v for k, v in PERIOD.items() if k != "timezone"}).json()

        assert body["timezone"] == dashboard_module.DEFAULT_TIMEZONE


# --------------------------------------------------------------------------
# Platform filtering
# --------------------------------------------------------------------------


class TestPlatformFilter:
    def test_no_filter_returns_all_platforms_sorted(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()

        assert body["platform"] is None
        assert [item["platform"] for item in body["platforms"]] == ["instagram", "linkedin"]
        assert body["overview"]["platform_count"] == 2

    def test_filter_is_case_and_whitespace_insensitive(self, client, fake_db):
        body = get_overview(client, platform="  LinkedIn ", **PERIOD).json()

        assert body["platform"] == "linkedin"
        assert [item["platform"] for item in body["platforms"]] == ["linkedin"]
        assert body["overview"]["published_posts"] == 2
        assert body["overview"]["platform_count"] == 1

    def test_filter_limits_accounts_used_for_posts(self, client, fake_db, monkeypatch):
        seen = []
        original = dashboard_module._load_posts

        def spy(client_, account_ids):
            seen.append(set(account_ids))
            return original(client_, account_ids)

        monkeypatch.setattr(dashboard_module, "_load_posts", spy)

        get_overview(client, platform="instagram", **PERIOD)

        assert seen == [{ACCOUNT_IG}]

    def test_unknown_platform_returns_empty_without_loading_posts(self, client, monkeypatch):
        calls = patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, [])

        response = get_overview(client, platform="tiktok", **PERIOD)
        body = response.json()

        assert response.status_code == 200
        assert body["platform"] == "tiktok"
        assert body["platforms"] == []
        assert body["overview"]["status"] == STATUS_INSUFFICIENT
        assert body["overview"]["reason"] == REASON_NO_POSTS
        assert calls["posts"] == []

    def test_account_platform_labels_are_normalized(self, client, monkeypatch):
        posts = [
            make_post(
                "p1",
                ACCOUNT_IG,
                "2026-03-03T10:00:00+00:00",
                [snapshot("2026-03-04T00:00:00+00:00", views=10, likes=1, comments=0, shares=0)],
            )
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "  Instagram "}, posts)

        body = get_overview(client, platform="instagram", **PERIOD).json()

        assert [item["platform"] for item in body["platforms"]] == ["instagram"]


# --------------------------------------------------------------------------
# Supabase loading, pagination and failures
# --------------------------------------------------------------------------


class TestSupabaseLoading:
    def test_accounts_and_posts_are_loaded_once_each_scope(self, client, fake_db):
        response = get_overview(client, **PERIOD)

        assert response.status_code == 200
        assert fake_db.executions_for("account")
        assert fake_db.executions_for("post")

    def test_posts_beyond_one_page_are_all_loaded(self, client, monkeypatch):
        total = 2350
        posts = [
            make_post(
                f"bulk-{index:05d}",
                ACCOUNT_IG,
                "2026-03-05T10:00:00+00:00",
                [snapshot("2026-03-06T00:00:00+00:00", views=100, likes=10, comments=0, shares=0)],
            )
            for index in range(total)
        ]
        db = FakeSupabase(
            accounts=[
                {"id": ACCOUNT_IG, "workspace_id": WORKSPACE_ID, "platform": "instagram"},
            ],
            posts=posts,
        )
        monkeypatch.setattr(dashboard_module, "get_supabase_client", lambda: db)

        body = get_overview(client, **PERIOD).json()
        instagram = platform_by_name(body, "instagram")

        assert instagram["published_posts"] == total
        assert instagram["totals"]["views"] == {"total": total * 100, "reporting_posts": total}
        assert len(db.executions_for("post")) > 1

    def test_accounts_beyond_one_page_are_all_loaded(self, client, monkeypatch):
        total = 1150
        accounts = [
            {
                "id": f"bbbbbbbb-bbbb-4bbb-8bbb-{index:012d}",
                "workspace_id": WORKSPACE_ID,
                "platform": "instagram",
            }
            for index in range(total)
        ]
        posts = [
            make_post(
                f"acct-post-{index}",
                account["id"],
                "2026-03-05T10:00:00+00:00",
                [snapshot("2026-03-06T00:00:00+00:00", views=10, likes=1, comments=0, shares=0)],
            )
            for index, account in enumerate(accounts)
        ]
        db = FakeSupabase(accounts=accounts, posts=posts)
        monkeypatch.setattr(dashboard_module, "get_supabase_client", lambda: db)

        body = get_overview(client, **PERIOD).json()

        assert body["overview"]["published_posts"] == total
        assert body["overview"]["platform_count"] == 1
        assert len(db.executions_for("account")) > 1

    def test_workspace_without_accounts_is_empty_and_skips_posts(self, client, monkeypatch):
        calls = patch_loaders(monkeypatch, {}, [])

        body = get_overview(client, **PERIOD).json()

        assert body["platforms"] == []
        assert body["overview"]["reason"] == REASON_NO_POSTS
        assert calls["posts"] == []

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("supabase not configured"),
            APIError({"message": "boom", "code": "500", "details": "", "hint": ""}),
            httpx.ConnectError("connection refused"),
        ],
        ids=["runtime", "api", "http"],
    )
    @pytest.mark.parametrize("failing", ["accounts", "posts"])
    def test_supabase_failures_return_503(self, client, monkeypatch, error, failing):
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, [])

        def boom(*args, **kwargs):
            raise error

        loader_name = "_load_dashboard_accounts" if failing == "accounts" else "_load_posts"
        monkeypatch.setattr(dashboard_module, loader_name, boom)
        response = get_overview(client, **PERIOD)

        assert response.status_code == 503
        assert response.json()["detail"] == "Could not load dashboard analytics."

    def test_client_construction_failure_returns_503(self, client, monkeypatch):
        def boom():
            raise RuntimeError("missing credentials")

        monkeypatch.setattr(dashboard_module, "get_supabase_client", boom)

        assert get_overview(client, **PERIOD).status_code == 503


# --------------------------------------------------------------------------
# Eligibility, deduplication and snapshot selection (fixture-backed)
# --------------------------------------------------------------------------


class TestEligibilityAndSnapshots:
    def test_only_published_dated_posts_in_period_count(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()

        instagram = platform_by_name(body, "instagram")
        linkedin = platform_by_name(body, "linkedin")
        assert instagram["published_posts"] == 7
        assert linkedin["published_posts"] == 2
        assert body["overview"]["published_posts"] == 9

    def test_status_is_case_insensitive(self, client, monkeypatch):
        posts = [
            make_post("a", ACCOUNT_IG, "2026-03-03T10:00:00+00:00", [], status=" Published "),
            make_post("b", ACCOUNT_IG, "2026-03-03T11:00:00+00:00", [], status="scheduled"),
            make_post("c", ACCOUNT_IG, "2026-03-03T12:00:00+00:00", [], status="failed"),
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)

        body = get_overview(client, **PERIOD).json()

        assert body["overview"]["published_posts"] == 1

    def test_duplicate_post_rows_are_merged_to_one_post(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()
        instagram = platform_by_name(body, "instagram")

        # ig-post-2 appears twice; earliest publish date is 03-04 and the later
        # snapshot (views 2000) wins over the earlier row's (views 1500).
        assert instagram["published_posts"] == 7
        assert instagram["totals"]["views"]["total"] == 3000 + 2000 + 800 + 600

    def test_latest_valid_snapshot_is_used_not_summed(self, client, fake_db):
        instagram = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")

        # ig-post-1 has three snapshots: the newest is invalid (likes -1), so the
        # 03-10 snapshot is used and the 03-04 one is not added to it.
        assert instagram["totals"]["reach"]["total"] == 2000
        assert instagram["totals"]["likes"]["total"] == 100 + 60 + 20 + 0
        assert instagram["totals"]["comments"]["total"] == 20 + 5 + 0 + 0
        assert instagram["totals"]["shares"]["total"] == 10 + 5 + 0 + 0

    def test_invalid_only_snapshot_counts_as_published_without_metrics(self, client, fake_db):
        instagram = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")

        # ig-post-5 (negative likes) and ig-post-6 (no snapshots) and the edge post
        # are published but have no valid snapshot.
        assert instagram["published_posts"] == 7
        assert instagram["posts_with_metrics"] == 4

    def test_draft_undated_and_out_of_period_posts_are_excluded(self, client, fake_db):
        instagram = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")

        assert instagram["totals"]["views"]["total"] == 6400
        assert instagram["totals"]["views"]["total"] not in (6400 + 777, 6400 + 888, 6400 + 500)

    def test_period_is_inclusive_in_selected_timezone(self, client, fake_db):
        utc_total = get_overview(client, **PERIOD).json()["overview"]["published_posts"]
        ist_total = get_overview(client, **{**PERIOD, "timezone": "Asia/Kolkata"}).json()[
            "overview"
        ]["published_posts"]

        # One late-UTC post leaves the window in IST, one early post enters it.
        assert utc_total == ist_total == 9


# --------------------------------------------------------------------------
# Platform-separated totals and engagement
# --------------------------------------------------------------------------


class TestTotalsAndEngagement:
    def test_instagram_totals(self, client, fake_db):
        totals = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")["totals"]

        assert totals["views"] == {"total": 6400, "reporting_posts": 4}
        assert totals["reach"] == {"total": 2000, "reporting_posts": 2}
        assert totals["impressions"] == {"total": 4000, "reporting_posts": 3}
        assert totals["likes"] == {"total": 180, "reporting_posts": 4}
        assert totals["comments"] == {"total": 25, "reporting_posts": 4}
        assert totals["shares"] == {"total": 15, "reporting_posts": 4}

    def test_linkedin_totals_do_not_include_instagram(self, client, fake_db):
        totals = platform_by_name(get_overview(client, **PERIOD).json(), "linkedin")["totals"]

        assert totals["views"] == {"total": None, "reporting_posts": 0}
        assert totals["reach"] == {"total": 500, "reporting_posts": 1}
        assert totals["impressions"] == {"total": 1300, "reporting_posts": 2}
        assert totals["likes"] == {"total": 45, "reporting_posts": 2}
        assert totals["comments"] == {"total": 19, "reporting_posts": 2}
        assert totals["shares"] == {"total": 14, "reporting_posts": 2}

    def test_engagement_groups_follow_denominator_precedence(self, client, fake_db):
        engagement = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")[
            "engagement"
        ]
        groups = groups_by_source(engagement["groups"])

        assert engagement["status"] == STATUS_OK
        assert engagement["reason"] is None
        assert engagement["analyzed_posts"] == 4
        assert list(groups) == [s for s in DENOMINATOR_SOURCES if s in groups]
        # ig-post-1 has reach, so reach wins over impressions and views.
        assert groups["reach"]["analyzed_posts"] == 1
        assert groups["reach"]["average_engagement_rate"] == pytest.approx(6.5)
        # ig-post-2 (no reach) and ig-post-4 (reach 0) fall back to impressions.
        assert groups["impressions"]["analyzed_posts"] == 2
        assert groups["impressions"]["average_engagement_rate"] == pytest.approx(3.5)
        # ig-post-3 only has views.
        assert groups["views"]["analyzed_posts"] == 1
        assert groups["views"]["average_engagement_rate"] == pytest.approx(2.5)

    def test_engagement_groups_are_separate_per_platform(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()
        instagram = groups_by_source(platform_by_name(body, "instagram")["engagement"]["groups"])
        linkedin = groups_by_source(platform_by_name(body, "linkedin")["engagement"]["groups"])

        assert set(instagram) == {"reach", "impressions", "views"}
        assert set(linkedin) == {"reach", "impressions"}
        assert linkedin["reach"]["average_engagement_rate"] == pytest.approx(10.0)
        assert linkedin["impressions"]["average_engagement_rate"] == pytest.approx(7.0)
        assert linkedin["reach"]["analyzed_posts"] == 1
        assert linkedin["impressions"]["analyzed_posts"] == 1

    def test_denominator_sources_are_never_blended(self, client, fake_db):
        groups = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")["engagement"][
            "groups"
        ]

        assert sum(group["analyzed_posts"] for group in groups) == 4
        assert len({group["denominator_source"] for group in groups}) == len(groups)

    def test_platform_filter_matches_unfiltered_platform_data(self, client, fake_db):
        full = platform_by_name(get_overview(client, **PERIOD).json(), "linkedin")
        filtered = get_overview(client, platform="linkedin", **PERIOD).json()["platforms"][0]

        assert filtered == full


# --------------------------------------------------------------------------
# Missing metrics versus genuine zero values
# --------------------------------------------------------------------------


class TestMissingVersusZero:
    def test_zero_is_reported_and_missing_is_not(self, client, fake_db):
        totals = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")["totals"]

        # ig-post-4 reports reach 0; ig-post-2 and ig-post-3 omit reach.
        assert totals["reach"]["reporting_posts"] == 2
        assert totals["reach"]["total"] == 2000

    def test_all_zero_snapshot_has_zero_totals_and_no_engagement(self, client, monkeypatch):
        posts = [
            make_post(
                "zeros",
                ACCOUNT_IG,
                "2026-03-03T10:00:00+00:00",
                [
                    snapshot(
                        "2026-03-04T00:00:00+00:00",
                        views=0,
                        likes=0,
                        comments=0,
                        shares=0,
                    )
                ],
            )
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)

        instagram = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")

        assert instagram["posts_with_metrics"] == 1
        assert instagram["totals"]["views"] == {"total": 0, "reporting_posts": 1}
        assert instagram["totals"]["likes"] == {"total": 0, "reporting_posts": 1}
        assert instagram["totals"]["reach"] == {"total": None, "reporting_posts": 0}
        assert instagram["engagement"]["status"] == STATUS_INSUFFICIENT
        assert instagram["engagement"]["reason"] == REASON_NO_USABLE_DENOMINATOR
        assert instagram["engagement"]["groups"] == []

    def test_zero_engagement_rate_is_a_real_rate(self, client, monkeypatch):
        posts = [
            make_post(
                "quiet",
                ACCOUNT_IG,
                "2026-03-03T10:00:00+00:00",
                [
                    snapshot(
                        "2026-03-04T00:00:00+00:00",
                        reach=300,
                        likes=0,
                        comments=0,
                        shares=0,
                    )
                ],
            )
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)

        engagement = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")[
            "engagement"
        ]

        assert engagement["status"] == STATUS_OK
        assert groups_by_source(engagement["groups"])["reach"]["average_engagement_rate"] == 0.0


# --------------------------------------------------------------------------
# Weekly trend through the API
# --------------------------------------------------------------------------


class TestWeeklyTrend:
    def test_weekly_buckets_are_monday_aligned_and_clipped(self, client, fake_db):
        trend = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")["trend"]

        assert [(b["bucket_start"], b["bucket_end"]) for b in trend] == [
            ("2026-03-01", "2026-03-01"),
            ("2026-03-02", "2026-03-08"),
            ("2026-03-09", "2026-03-14"),
        ]

    def test_trend_counts_and_zero_filled_buckets(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()

        instagram = platform_by_name(body, "instagram")["trend"]
        linkedin = platform_by_name(body, "linkedin")["trend"]
        assert [b["published_posts"] for b in instagram] == [0, 4, 3]
        assert [b["published_posts"] for b in linkedin] == [0, 1, 1]
        assert instagram[0]["engagement"] == []

    def test_trend_engagement_is_grouped_by_source(self, client, fake_db):
        trend = platform_by_name(get_overview(client, **PERIOD).json(), "instagram")["trend"]

        week_two = groups_by_source(trend[1]["engagement"])
        week_three = groups_by_source(trend[2]["engagement"])
        assert set(week_two) == {"reach", "impressions"}
        assert week_two["reach"]["average_engagement_rate"] == pytest.approx(6.5)
        assert week_two["impressions"]["average_engagement_rate"] == pytest.approx(7.0)
        assert set(week_three) == {"impressions", "views"}
        assert week_three["impressions"]["average_engagement_rate"] == pytest.approx(0.0)
        assert week_three["views"]["average_engagement_rate"] == pytest.approx(2.5)

    def test_api_always_returns_default_granularity(self, client, fake_db):
        body = get_overview(client, granularity="day", **PERIOD).json()

        assert body["granularity"] == DEFAULT_GRANULARITY == "week"
        assert len(platform_by_name(body, "instagram")["trend"]) == 3

    def test_single_day_period_has_one_bucket(self, client, fake_db):
        body = get_overview(client, period_start="2026-03-04", period_end="2026-03-04").json()

        trend = platform_by_name(body, "instagram")["trend"]
        assert len(trend) == 1
        assert trend[0]["bucket_start"] == trend[0]["bucket_end"] == "2026-03-04"
        assert trend[0]["published_posts"] == 1


# --------------------------------------------------------------------------
# Daily / weekly calculation behaviour (calculation layer)
# --------------------------------------------------------------------------


def _calc_rows():
    return [
        {
            "id": "d1",
            "status": "published",
            "published_at": "2026-03-02T10:00:00+00:00",
            "platform": "instagram",
            "post_metrics": [
                snapshot("2026-03-03T00:00:00+00:00", reach=100, likes=10, comments=0, shares=0)
            ],
        },
        {
            "id": "d2",
            "status": "published",
            "published_at": "2026-03-04T10:00:00+00:00",
            "platform": "instagram",
            "post_metrics": [],
        },
    ]


class TestGranularity:
    def test_daily_buckets_cover_every_day(self):
        result = calculate_dashboard_overview(
            _calc_rows(),
            period_start=date(2026, 3, 1),
            period_end=date(2026, 3, 7),
            tz=UTC,
            granularity="day",
        )

        trend = result.platforms[0].trend
        assert [bucket.bucket_start for bucket in trend] == [
            date(2026, 3, day) for day in range(1, 8)
        ]
        assert [bucket.published_posts for bucket in trend] == [0, 1, 0, 1, 0, 0, 0]
        assert trend[1].engagement[0].denominator_source == "reach"
        assert trend[1].engagement[0].average_engagement_rate == pytest.approx(10.0)

    def test_weekly_buckets_start_on_monday(self):
        result = calculate_dashboard_overview(
            _calc_rows(),
            period_start=date(2026, 3, 1),
            period_end=date(2026, 3, 15),
            tz=UTC,
            granularity="week",
        )

        starts = [bucket.bucket_start for bucket in result.platforms[0].trend]
        assert starts == [date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 9)]
        assert all(start.weekday() == 0 for start in starts[1:])

    def test_daily_period_over_366_days_is_rejected(self):
        with pytest.raises(ValueError, match="366"):
            calculate_dashboard_overview(
                _calc_rows(),
                period_start=date(2025, 1, 1),
                period_end=date(2026, 3, 1),
                tz=UTC,
                granularity="day",
            )

    def test_daily_period_of_exactly_366_days_is_allowed(self):
        result = calculate_dashboard_overview(
            _calc_rows(),
            period_start=date(2025, 3, 2),
            period_end=date(2026, 3, 2),
            tz=UTC,
            granularity="day",
        )

        assert len(result.platforms[0].trend) == 366

    def test_unsupported_granularity_is_rejected(self):
        with pytest.raises(ValueError, match="granularity"):
            calculate_dashboard_overview(_calc_rows(), granularity="month")  # type: ignore[arg-type]

    def test_weekly_totals_match_daily_totals(self):
        kwargs = {"period_start": date(2026, 3, 1), "period_end": date(2026, 3, 14), "tz": UTC}
        daily = calculate_dashboard_overview(_calc_rows(), granularity="day", **kwargs)
        weekly = calculate_dashboard_overview(_calc_rows(), granularity="week", **kwargs)

        assert sum(b.published_posts for b in daily.platforms[0].trend) == 2
        assert sum(b.published_posts for b in weekly.platforms[0].trend) == 2
        assert daily.platforms[0].totals == weekly.platforms[0].totals


# --------------------------------------------------------------------------
# Calculation-level duplicate and row-shape rules
# --------------------------------------------------------------------------


class TestCalculationRules:
    def _conflict_rows(self, ig_published: str, li_published: str):
        return [
            {
                "id": "shared",
                "status": "published",
                "published_at": ig_published,
                "platform": "instagram",
                "post_metrics": [
                    snapshot("2026-03-05T00:00:00+00:00", views=100, likes=10, comments=0, shares=0)
                ],
            },
            {
                "id": "shared",
                "status": "published",
                "published_at": li_published,
                "platform": "linkedin",
                "post_metrics": [
                    snapshot("2026-03-06T00:00:00+00:00", views=200, likes=50, comments=0, shares=0)
                ],
            },
        ]

    def _totals(self, result, platform):
        return next(item for item in result.platforms if item.platform == platform).totals

    @pytest.mark.parametrize("reverse", [False, True])
    def test_cross_platform_conflict_goes_to_earliest_published(self, reverse):
        rows = self._conflict_rows("2026-03-02T10:00:00+00:00", "2026-03-02T09:00:00+00:00")
        if reverse:
            rows.reverse()

        result = calculate_dashboard_overview(rows, tz=UTC)

        assert [item.platform for item in result.platforms] == ["linkedin"]
        assert self._totals(result, "linkedin")["views"].total == 200
        assert result.overview.published_posts == 1

    @pytest.mark.parametrize("reverse", [False, True])
    def test_cross_platform_tie_goes_to_alphabetically_first_platform(self, reverse):
        rows = self._conflict_rows("2026-03-02T10:00:00+00:00", "2026-03-02T10:00:00+00:00")
        if reverse:
            rows.reverse()

        result = calculate_dashboard_overview(rows, tz=UTC)

        assert [item.platform for item in result.platforms] == ["instagram"]
        assert self._totals(result, "instagram")["views"].total == 100
        assert self._totals(result, "instagram")["likes"].total == 10

    def test_rows_without_id_are_not_deduplicated(self):
        rows = [
            {
                "id": None,
                "status": "published",
                "published_at": "2026-03-02T10:00:00+00:00",
                "platform": "instagram",
                "post_metrics": [],
            }
            for _ in range(2)
        ]

        result = calculate_dashboard_overview(rows, tz=UTC)

        assert result.overview.published_posts == 2

    def test_naive_timestamps_are_treated_as_utc(self):
        rows = [
            {
                "id": "naive",
                "status": "published",
                "published_at": "2026-03-02T23:30:00",
                "platform": "instagram",
                "post_metrics": [],
            }
        ]

        result = calculate_dashboard_overview(rows, tz=UTC)

        assert result.period_start == date(2026, 3, 2)

    def test_platform_can_come_from_nested_account_and_metrics_fallback(self):
        rows = [
            {
                "id": "nested",
                "status": "published",
                "published_at": "2026-03-02T10:00:00+00:00",
                "social_accounts": {"platform": " LinkedIn "},
                "metrics": [
                    snapshot(
                        "2026-03-03T00:00:00+00:00", impressions=50, likes=5, comments=0, shares=0
                    )
                ],
            }
        ]

        result = calculate_dashboard_overview(rows, tz=UTC)

        assert [item.platform for item in result.platforms] == ["linkedin"]
        assert result.platforms[0].totals["impressions"].total == 50

    def test_rows_without_platform_are_ignored(self):
        rows = [
            {
                "id": "orphan",
                "status": "published",
                "published_at": "2026-03-02T10:00:00+00:00",
                "post_metrics": [],
            }
        ]

        result = calculate_dashboard_overview(rows, tz=UTC)

        assert result.platforms == []
        assert result.overview.reason == REASON_NO_POSTS


# --------------------------------------------------------------------------
# Empty and insufficient-data states
# --------------------------------------------------------------------------


class TestEmptyAndInsufficient:
    def test_no_posts_at_all(self, client, monkeypatch):
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, [])

        response = get_overview(client, **PERIOD)
        body = response.json()

        assert response.status_code == 200
        assert body["platforms"] == []
        assert body["overview"]["status"] == STATUS_INSUFFICIENT
        assert body["overview"]["reason"] == REASON_NO_POSTS
        assert body["overview"]["published_posts"] == 0
        assert body["overview"]["posts_with_metrics"] == 0
        assert body["overview"]["platform_count"] == 0
        assert body["period_start"] == "2026-03-01"
        assert body["period_end"] == "2026-03-14"

    def test_no_posts_and_no_period_has_null_bounds(self, client, monkeypatch):
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, [])

        body = get_overview(client).json()

        assert body["period_start"] is None
        assert body["period_end"] is None
        assert body["platforms"] == []

    def test_only_ineligible_posts(self, client, monkeypatch):
        posts = [
            make_post("d", ACCOUNT_IG, "2026-03-03T10:00:00+00:00", [], status="draft"),
            make_post("u", ACCOUNT_IG, None, [], status="published"),
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)

        body = get_overview(client, **PERIOD).json()

        assert body["platforms"] == []
        assert body["overview"]["status"] == STATUS_INSUFFICIENT
        assert body["overview"]["reason"] == REASON_NO_ELIGIBLE_POSTS

    def test_posts_without_valid_snapshots(self, client, monkeypatch):
        posts = [
            make_post("a", ACCOUNT_IG, "2026-03-03T10:00:00+00:00", []),
            make_post(
                "b",
                ACCOUNT_IG,
                "2026-03-04T10:00:00+00:00",
                [snapshot("2026-03-05T00:00:00+00:00", views=10, likes=-1, comments=0, shares=0)],
            ),
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)

        body = get_overview(client, **PERIOD).json()
        instagram = platform_by_name(body, "instagram")

        assert body["overview"]["status"] == STATUS_INSUFFICIENT
        assert body["overview"]["reason"] == REASON_NO_PLATFORM_SUFFICIENT
        assert body["overview"]["published_posts"] == 2
        assert body["overview"]["posts_with_metrics"] == 0
        assert instagram["engagement"]["status"] == STATUS_INSUFFICIENT
        assert instagram["engagement"]["reason"] == REASON_NO_VALID_SNAPSHOTS
        assert instagram["engagement"]["groups"] == []
        assert all(
            item == {"total": None, "reporting_posts": 0} for item in instagram["totals"].values()
        )

    def test_overall_status_is_ok_when_any_platform_has_engagement(self, client, monkeypatch):
        posts = [
            make_post("ig", ACCOUNT_IG, "2026-03-03T10:00:00+00:00", []),
            make_post(
                "li",
                ACCOUNT_LI,
                "2026-03-04T10:00:00+00:00",
                [snapshot("2026-03-05T00:00:00+00:00", reach=100, likes=5, comments=0, shares=0)],
            ),
        ]
        patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram", ACCOUNT_LI: "linkedin"}, posts)

        body = get_overview(client, **PERIOD).json()

        assert body["overview"]["status"] == STATUS_OK
        assert body["overview"]["reason"] is None
        assert platform_by_name(body, "instagram")["engagement"]["status"] == STATUS_INSUFFICIENT
        assert platform_by_name(body, "linkedin")["engagement"]["status"] == STATUS_OK

    def test_period_with_no_matching_posts(self, client, fake_db):
        body = get_overview(client, period_start="2025-01-01", period_end="2025-01-31").json()

        assert body["platforms"] == []
        assert body["overview"]["status"] == STATUS_INSUFFICIENT
        assert body["overview"]["published_posts"] == 0


# --------------------------------------------------------------------------
# Response schema and serialization
# --------------------------------------------------------------------------


class TestResponseSchema:
    def test_top_level_shape(self, client, fake_db):
        response = get_overview(client, **PERIOD)
        body = response.json()

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        assert set(body) == {
            "workspace_id",
            "timezone",
            "period_start",
            "period_end",
            "granularity",
            "platform",
            "overview",
            "platforms",
            "insights",
        }
        assert set(body["insights"]) == {
            "top_posts",
            "bottom_posts",
            "format_comparison",
            "account_breakdown",
            "sentiment",
        }
        assert body["workspace_id"] == WORKSPACE_ID
        assert body["timezone"] == "UTC"
        assert body["granularity"] == "week"
        assert body["platform"] is None

    def test_overview_summary_shape_and_values(self, client, fake_db):
        overview = get_overview(client, **PERIOD).json()["overview"]

        assert set(overview) == {
            "status",
            "reason",
            "published_posts",
            "active_posting_days",
            "total_days",
            "posts_with_metrics",
            "platform_count",
        }
        assert overview["status"] == STATUS_OK
        assert overview["reason"] is None
        assert overview["published_posts"] == 9
        assert overview["posts_with_metrics"] == 6
        assert overview["platform_count"] == 2
        assert overview["active_posting_days"] == 8
        assert overview["total_days"] == 14

    def test_platform_shape(self, client, fake_db):
        for platform in get_overview(client, **PERIOD).json()["platforms"]:
            assert set(platform) == {
                "platform",
                "published_posts",
                "posts_with_metrics",
                "totals",
                "engagement",
                "trend",
            }
            assert list(platform["totals"]) == METRIC_NAMES
            for total in platform["totals"].values():
                assert set(total) == {"total", "reporting_posts"}
            assert set(platform["engagement"]) == {
                "status",
                "reason",
                "analyzed_posts",
                "groups",
            }
            for group in platform["engagement"]["groups"]:
                assert set(group) == {
                    "denominator_source",
                    "analyzed_posts",
                    "average_engagement_rate",
                }
            for bucket in platform["trend"]:
                assert set(bucket) == {
                    "bucket_start",
                    "bucket_end",
                    "published_posts",
                    "engagement",
                }

    def test_dates_are_iso_strings(self, client, fake_db):
        body = get_overview(client, **PERIOD).json()

        assert body["period_start"] == "2026-03-01"
        assert body["period_end"] == "2026-03-14"
        for platform in body["platforms"]:
            for bucket in platform["trend"]:
                date.fromisoformat(bucket["bucket_start"])
                date.fromisoformat(bucket["bucket_end"])

    def test_period_is_inferred_from_posts_when_omitted(self, client, fake_db):
        body = get_overview(client, timezone="UTC").json()

        assert body["period_start"] == "2026-02-20"
        assert body["period_end"] == "2026-03-20"

    def test_totals_are_json_numbers_or_null(self, client, fake_db):
        for platform in get_overview(client, **PERIOD).json()["platforms"]:
            for total in platform["totals"].values():
                assert total["total"] is None or isinstance(total["total"], (int, float))
                assert isinstance(total["reporting_posts"], int)

    def test_response_is_stable_across_requests(self, client, fake_db):
        first = get_overview(client, **PERIOD).json()
        second = get_overview(client, **PERIOD).json()

        assert first == second
        assert fake_db.posts == FIXTURE["posts"]


# --------------------------------------------------------------------------
# Raw metric availability: reported zero versus missing
# --------------------------------------------------------------------------


def _instagram_overview(client, monkeypatch, snapshots):
    posts = [
        make_post(f"avail-{index}", ACCOUNT_IG, f"2026-03-0{index + 2}T10:00:00+00:00", [item])
        for index, item in enumerate(snapshots)
    ]
    patch_loaders(monkeypatch, {ACCOUNT_IG: "instagram"}, posts)
    return platform_by_name(get_overview(client, **PERIOD).json(), "instagram")


class TestMetricAvailability:
    def test_genuine_zero_is_reported(self, client, monkeypatch):
        instagram = _instagram_overview(
            client,
            monkeypatch,
            [snapshot("2026-03-05T00:00:00+00:00", reach=100, likes=0, comments=0, shares=0)],
        )

        for metric in ("likes", "comments", "shares"):
            assert instagram["totals"][metric] == {"total": 0, "reporting_posts": 1}

    @pytest.mark.parametrize("missing_as", ["omitted", "none"])
    def test_missing_metric_is_not_reported(self, client, monkeypatch, missing_as):
        metrics = {"reach": 100, "likes": 5}
        if missing_as == "none":
            metrics.update(comments=None, shares=None)

        instagram = _instagram_overview(
            client, monkeypatch, [snapshot("2026-03-05T00:00:00+00:00", **metrics)]
        )

        assert instagram["totals"]["likes"] == {"total": 5, "reporting_posts": 1}
        assert instagram["totals"]["comments"] == {"total": None, "reporting_posts": 0}
        assert instagram["totals"]["shares"] == {"total": None, "reporting_posts": 0}

    def test_zero_and_missing_across_posts_count_only_the_reporter(self, client, monkeypatch):
        instagram = _instagram_overview(
            client,
            monkeypatch,
            [
                snapshot("2026-03-05T00:00:00+00:00", reach=100, likes=0, comments=0, shares=0),
                snapshot("2026-03-06T00:00:00+00:00", reach=100, comments=10),
            ],
        )

        assert instagram["totals"]["likes"] == {"total": 0, "reporting_posts": 1}
        assert instagram["totals"]["comments"] == {"total": 10, "reporting_posts": 2}
        assert instagram["totals"]["shares"] == {"total": 0, "reporting_posts": 1}

    def test_missing_interactions_do_not_count_as_zero_for_engagement(self, client, monkeypatch):
        instagram = _instagram_overview(
            client,
            monkeypatch,
            [
                snapshot("2026-03-05T00:00:00+00:00", reach=100, likes=0, comments=0, shares=0),
                snapshot("2026-03-06T00:00:00+00:00", reach=100, comments=10),
            ],
        )

        groups = groups_by_source(instagram["engagement"]["groups"])
        assert groups["reach"]["analyzed_posts"] == 1
        assert groups["reach"]["average_engagement_rate"] == pytest.approx(0.0)

    def test_metric_reported_by_no_snapshot_has_null_total(self, client, monkeypatch):
        instagram = _instagram_overview(
            client,
            monkeypatch,
            [
                snapshot("2026-03-05T00:00:00+00:00", reach=100, likes=5),
                snapshot("2026-03-06T00:00:00+00:00", reach=200, likes=7),
            ],
        )

        assert instagram["posts_with_metrics"] == 2
        for metric in ("views", "impressions", "comments", "shares"):
            assert instagram["totals"][metric] == {"total": None, "reporting_posts": 0}
        assert instagram["totals"]["likes"] == {"total": 12, "reporting_posts": 2}

    def test_invalid_latest_snapshot_does_not_contribute_availability(self, client, monkeypatch):
        instagram = _instagram_overview(
            client,
            monkeypatch,
            [snapshot("2026-03-05T00:00:00+00:00", reach=100, likes=-1, comments=3)],
        )

        assert instagram["posts_with_metrics"] == 0
        assert instagram["totals"]["comments"] == {"total": None, "reporting_posts": 0}


def _duplicate_rows(first: dict, second: dict) -> list[dict]:
    return [
        {
            "id": "dup",
            "status": "published",
            "published_at": "2026-03-02T10:00:00+00:00",
            "platform": "instagram",
            "post_metrics": [item],
        }
        for item in (first, second)
    ]


class TestEquivalentDuplicateSnapshots:
    # Equal-time snapshots prefer the measured zero over a missing value,
    # independently of input order.
    zero_likes = snapshot("2026-03-03T00:00:00+00:00", views=100, likes=0, comments=0, shares=0)
    missing_likes = snapshot("2026-03-03T00:00:00+00:00", views=100, comments=0, shares=0)

    @pytest.mark.parametrize("zero_first", [True, False])
    def test_availability_is_merged_across_equivalent_snapshots(self, zero_first):
        first, second = (
            (self.zero_likes, self.missing_likes)
            if zero_first
            else (self.missing_likes, self.zero_likes)
        )

        result = calculate_dashboard_overview(_duplicate_rows(first, second), tz=UTC)

        likes = result.platforms[0].totals["likes"]
        assert (likes.total, likes.reporting_posts) == (0, 1)
        assert result.overview.published_posts == 1

    @pytest.mark.parametrize("zero_first", [True, False])
    def test_engagement_is_unaffected_by_availability_merging(self, zero_first):
        first, second = (
            (self.zero_likes, self.missing_likes)
            if zero_first
            else (self.missing_likes, self.zero_likes)
        )

        result = calculate_dashboard_overview(_duplicate_rows(first, second), tz=UTC)

        group = result.platforms[0].engagement.groups[0]
        assert group.denominator_source == "views"
        assert group.analyzed_posts == 1
        assert group.average_engagement_rate == 0.0


class TestDashboardSentimentIntegration:
    def test_sentiment_uses_latest_results_and_workspace_feedback(
        self,
        client,
        fake_db,
    ):
        fake_db.feedback.extend(
            INSIGHTS_FIXTURE["feedback"]
        )
        fake_db.sentiments.extend(
            INSIGHTS_FIXTURE["sentiments"]
        )


        response = get_overview(client, **PERIOD)

        assert response.status_code == 200

        sentiment = response.json()["insights"]["sentiment"]

        assert sentiment == {
            "analyzed_feedback": 2,
            "counts": {
                "negative": 1,
                "positive": 1,
            },
            "average_scores": {
                "negative": -0.8,
                "positive": 0.6,
            },
        }

        assert fake_db.executions_for("feedback")
        assert fake_db.executions_for("sentiment")

    def test_empty_feedback_returns_empty_sentiment_summary(
        self,
        client,
        fake_db,
    ):
        response = get_overview(client, **PERIOD)

        assert response.status_code == 200
        assert response.json()["insights"]["sentiment"] == {
            "analyzed_feedback": 0,
            "counts": {},
            "average_scores": {},
        }
