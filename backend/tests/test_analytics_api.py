import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from metric_fixture_helpers import measured_snapshot
from postgrest.exceptions import APIError

from app.api.v1 import analytics as analytics_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.llm.schemas.strategy_explanation import (
    ActionExplanation,
    FindingExplanation,
    StrategyExplanation,
)
from app.main import app

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"
ACC_YT_A = "aaaaaaaa-0000-0000-0000-00000000000a"
ACC_IG_A = "aaaaaaaa-0000-0000-0000-00000000000b"
ACC_TT_B = "bbbbbbbb-0000-0000-0000-00000000000c"

POST_COLUMNS = (
    "id,social_account_id,post_type,status,published_at,"
    "post_metrics(recorded_at,views,likes,comments,shares,reach,impressions,metric_snapshot)"
)
RESPONSE_KEYS = {
    "workspace_id",
    "timezone",
    "period_start",
    "period_end",
    "posting_habits",
    "posting_times",
}


# --- Supabase test double --------------------------------------------------------


class _Query:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.columns = None
        self.eq_filters = {}
        self.in_filters = {}
        self.orders = []
        self.window = None

    def select(self, columns):
        self.columns = columns
        return self

    def eq(self, column, value):
        self.eq_filters[column] = value
        return self

    def in_(self, column, values):
        self.in_filters[column] = list(values)
        return self

    def order(self, column, desc=False):
        self.orders.append((column, desc))
        return self

    def range(self, start, end):
        # Inclusive on both ends, like PostgREST.
        self.window = (start, end)
        return self

    def execute(self):
        self.client.calls.append(self)
        if self.client.fail_on == self.table:
            raise self.client.error
        data = [
            row
            for row in self.client.tables.get(self.table, [])
            if all(row.get(k) == v for k, v in self.eq_filters.items())
            and (
                self.client.ignore_in_filter
                or all(row.get(k) in values for k, values in self.in_filters.items())
            )
        ]
        for column, desc in reversed(self.orders):
            data.sort(key=lambda r, c=column: r.get(c), reverse=desc)
        if self.window is not None:
            start, end = self.window
            data = data[start : end + 1]
        return SimpleNamespace(data=data)


class _Client:
    def __init__(self, tables):
        self.tables = tables
        self.calls = []
        self.fail_on = None
        self.error = None
        self.ignore_in_filter = False

    def table(self, name):
        return _Query(self, name)

    def queries(self, table):
        return [q for q in self.calls if q.table == table]


# --- Data builders ---------------------------------------------------------------


def _snapshot(recorded_at="2026-12-20T00:00:00+00:00", **metrics):
    return measured_snapshot({"recorded_at": recorded_at, **metrics})


def _post(post_id, account, published_at, snapshots=None, status="published", **extra):
    return {
        "id": post_id,
        "social_account_id": account,
        "post_type": "video",
        "status": status,
        "published_at": published_at,
        "post_metrics": snapshots if snapshots is not None else [],
        **extra,
    }


def _rated(post_id, account, day, rate, hour=4):
    """Published 2026-12-<day> at <hour>:00Z with an engagement rate of `rate` % (views=100)."""
    return _post(
        post_id,
        account,
        f"2026-12-{day:02d}T{hour:02d}:00:00+00:00",
        [_snapshot(views=100, likes=rate, comments=0, shares=0)],
    )


def _platform(body, name):
    return next(p for p in body["posting_times"]["platforms"] if p["platform"] == name)


def _recs(platform):
    return [r for g in platform["comparison_groups"] for r in g["recommendations"]]


# --- Fixtures --------------------------------------------------------------------


@pytest.fixture
def db():
    return _Client(
        {
            "social_accounts": [
                {
                    "id": ACC_YT_A,
                    "workspace_id": WS_A,
                    "platform": "youtube",
                    "access_token": "tok-a1",
                },
                {
                    "id": ACC_IG_A,
                    "workspace_id": WS_A,
                    "platform": "instagram",
                    "access_token": "tok-a2",
                },
                {
                    "id": ACC_TT_B,
                    "workspace_id": WS_B,
                    "platform": "tiktok",
                    "access_token": "tok-b",
                },
            ],
            "posts": [],
        }
    )


@pytest.fixture
def client(db, monkeypatch):
    async def fake_verify(user_id, workspace_id):
        # The caller belongs to workspace A only.
        return workspace_id == WS_A

    app.dependency_overrides[get_current_user] = lambda: {"id": "user-1"}
    monkeypatch.setattr(auth_module, "verify_workspace_membership", fake_verify)
    monkeypatch.setattr(analytics_api, "get_supabase_client", lambda: db)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _get(client, workspace_id=WS_A, **params):
    return client.get(f"/api/v1/workspaces/{workspace_id}/analytics/habits", params=params)


def _spy(monkeypatch, name):
    original = getattr(analytics_api, name)
    calls = []

    def wrapper(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(analytics_api, name, wrapper)
    return calls


# --- 1. Success ------------------------------------------------------------------


def test_returns_posting_habits_and_posting_times(client, db):
    db.tables["posts"] = [
        _rated("p1", ACC_YT_A, 1, 10),
        _rated("p2", ACC_YT_A, 2, 10),
        _rated("p3", ACC_YT_A, 3, 10),
        _rated("p4", ACC_IG_A, 2, 50),
    ]

    response = _get(client)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == RESPONSE_KEYS
    assert body["workspace_id"] == WS_A
    assert body["timezone"] == "Asia/Kolkata"
    assert (body["period_start"], body["period_end"]) == ("2026-12-01", "2026-12-03")
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 4
    assert body["posting_habits"]["period_start"] == "2026-12-01"

    assert body["posting_times"]["status"] == "ok"
    assert [p["platform"] for p in body["posting_times"]["platforms"]] == ["instagram", "youtube"]

    youtube = _platform(body, "youtube")
    assert youtube["status"] == "ok"
    assert _recs(youtube) == [
        {
            "platform": "youtube",
            "denominator_source": "views",
            "rank": 1,
            "hour": 9,  # 04:00Z is 09:30 in Asia/Kolkata
            "sample_count": 3,
            "average_engagement_rate": 10.0,
        }
    ]
    # One Instagram post cannot reach the default minimum of 3; platforms are not pooled.
    instagram = _platform(body, "instagram")
    assert instagram["status"] == "insufficient_data"
    assert instagram["reason"] == "no_qualifying_hours"
    assert _recs(instagram) == []


# --- 2. Query flow and account-ID restriction ------------------------------------


def test_posts_are_queried_only_for_the_workspaces_account_ids(client, db):
    db.tables["posts"] = [_rated("p1", ACC_YT_A, 1, 10)]

    _get(client)

    assert [q.table for q in db.calls] == ["social_accounts", "posts"]
    accounts_query = db.queries("social_accounts")[0]
    assert accounts_query.columns == "id,platform"
    assert accounts_query.eq_filters == {"workspace_id": WS_A}

    posts_query = db.queries("posts")[0]
    assert posts_query.columns == POST_COLUMNS
    assert set(posts_query.in_filters) == {"social_account_id"}
    assert set(posts_query.in_filters["social_account_id"]) == {ACC_YT_A, ACC_IG_A}
    assert posts_query.eq_filters == {}


def test_rows_passed_to_calculations_carry_platform_and_all_snapshots(client, db, monkeypatch):
    habits_calls = _spy(monkeypatch, "calculate_posting_habits")
    times_calls = _spy(monkeypatch, "analyze_posting_times")
    old = _snapshot("2026-12-10T00:00:00+00:00", views=100, likes=50)
    new = _snapshot("2026-12-12T00:00:00+00:00", views=100, likes=10)
    db.tables["posts"] = [_post("p1", ACC_YT_A, "2026-12-01T04:00:00+00:00", [new, old])]

    _get(client, min_sample_size=2)

    (habits_args, habits_kwargs), (times_args, times_kwargs) = habits_calls[0], times_calls[0]
    assert habits_args[0] == times_args[0]
    [row] = times_args[0]
    assert row["platform"] == "youtube"
    assert row["post_metrics"] == [new, old]
    assert habits_kwargs["tz"].key == times_kwargs["tz"].key == "Asia/Kolkata"
    assert habits_kwargs["period_start"] is None and habits_kwargs["period_end"] is None
    assert times_kwargs["min_sample_size"] == 2


def test_posts_are_fetched_in_pages(client, db, monkeypatch):
    monkeypatch.setattr(analytics_api, "POSTS_PAGE_SIZE", 2)
    db.tables["posts"] = [_rated(f"p{n}", ACC_YT_A, n, 10) for n in range(1, 6)]

    body = _get(client).json()

    assert body["posting_habits"]["frequency"]["total_published_posts"] == 5
    assert [q.window for q in db.queries("posts")] == [(0, 1), (2, 3), (4, 5)]


# --- 3. Workspace isolation ------------------------------------------------------


def test_workspace_a_never_receives_workspace_b_posts(client, db):
    db.tables["posts"] = [
        _rated("a1", ACC_YT_A, 1, 10),
        _rated("b1", ACC_TT_B, 1, 90, hour=20),
        _rated("b2", ACC_TT_B, 2, 90, hour=20),
    ]

    response = _get(client, min_sample_size=1)

    body = response.json()
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 1
    assert [p["platform"] for p in body["posting_times"]["platforms"]] == ["youtube"]
    assert "tiktok" not in response.text
    assert ACC_TT_B not in db.queries("posts")[0].in_filters["social_account_id"]


def test_posts_outside_the_workspace_accounts_are_dropped_even_if_returned(client, db):
    db.ignore_in_filter = True  # simulate a query that failed to restrict rows
    db.tables["posts"] = [
        _rated("a1", ACC_YT_A, 1, 10),
        _rated("b1", ACC_TT_B, 1, 90, hour=20),
    ]

    body = _get(client, min_sample_size=1).json()

    assert body["posting_habits"]["frequency"]["total_published_posts"] == 1
    assert [p["platform"] for p in body["posting_times"]["platforms"]] == ["youtube"]


def test_member_of_workspace_b_gets_only_workspace_b_data(client, db, monkeypatch):
    async def allow_all(user_id, workspace_id):
        return True

    monkeypatch.setattr(auth_module, "verify_workspace_membership", allow_all)
    db.tables["posts"] = [
        _rated("a1", ACC_YT_A, 1, 10),
        _rated("b1", ACC_TT_B, 1, 90, hour=20),
        _rated("b2", ACC_TT_B, 2, 90, hour=20),
    ]

    body = _get(client, workspace_id=WS_B, min_sample_size=1).json()

    assert db.queries("social_accounts")[0].eq_filters == {"workspace_id": WS_B}
    assert db.queries("posts")[0].in_filters["social_account_id"] == [ACC_TT_B]
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 2
    assert [p["platform"] for p in body["posting_times"]["platforms"]] == ["tiktok"]


# --- 4 and 5. Empty states -------------------------------------------------------


def test_workspace_without_social_accounts_returns_empty_analytics(client, db):
    db.tables["social_accounts"] = []
    db.tables["posts"] = [_rated("b1", ACC_TT_B, 1, 90)]

    response = _get(client)

    assert response.status_code == 200
    body = response.json()
    assert db.queries("posts") == []
    assert (body["period_start"], body["period_end"]) == (None, None)
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 0
    assert body["posting_times"]["status"] == "insufficient_data"
    assert body["posting_times"]["reason"] == "no_posts"
    assert body["posting_times"]["platforms"] == []


def test_empty_workspace_with_explicit_period_reports_the_real_period(client, db):
    db.tables["social_accounts"] = []

    body = _get(client, period_start="2026-12-01", period_end="2026-12-07").json()

    assert (body["period_start"], body["period_end"]) == ("2026-12-01", "2026-12-07")
    assert body["posting_habits"]["consistency"]["total_days"] == 7
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 0


@pytest.mark.parametrize(
    "posts,reason",
    [
        ([], "no_posts"),
        (
            [
                _post(
                    "d1",
                    ACC_YT_A,
                    "2026-12-01T04:00:00+00:00",
                    [_snapshot(views=100, likes=5)],
                    status="draft",
                )
            ],
            "no_eligible_posts",
        ),
    ],
)
def test_accounts_without_published_posts(client, db, posts, reason):
    db.tables["posts"] = posts

    body = _get(client).json()

    assert len(db.queries("posts")) == 1
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 0
    assert body["posting_times"]["status"] == "insufficient_data"
    assert body["posting_times"]["reason"] == reason
    assert body["posting_times"]["platforms"] == []


# --- 6. Snapshots ----------------------------------------------------------------


@pytest.mark.parametrize("reverse", [False, True])
def test_latest_snapshot_is_used_regardless_of_order(client, db, reverse):
    snapshots = [
        _snapshot("2026-12-10T00:00:00+00:00", views=100, likes=50, comments=0, shares=0),
        _snapshot("2026-12-12T00:00:00+00:00", views=100, likes=10, comments=0, shares=0),
    ]
    if reverse:
        snapshots.reverse()
    db.tables["posts"] = [_post("p1", ACC_YT_A, "2026-12-01T04:00:00+00:00", snapshots)]

    body = _get(client, min_sample_size=1).json()

    [rec] = _recs(_platform(body, "youtube"))
    assert rec["sample_count"] == 1
    assert rec["average_engagement_rate"] == 10.0


# --- 7. Inclusive period filtering, applied to both analyses ----------------------


def test_period_bounds_are_inclusive_and_shared_by_both_analyses(client, db, monkeypatch):
    habits_calls = _spy(monkeypatch, "calculate_posting_habits")
    times_calls = _spy(monkeypatch, "analyze_posting_times")
    db.tables["posts"] = [
        _rated("p1", ACC_YT_A, 1, 90),
        _rated("p2", ACC_YT_A, 2, 10),
        _rated("p3", ACC_YT_A, 3, 30),
        _rated("p4", ACC_YT_A, 4, 90),
    ]

    body = _get(
        client, period_start="2026-12-02", period_end="2026-12-03", min_sample_size=1
    ).json()

    assert (body["period_start"], body["period_end"]) == ("2026-12-02", "2026-12-03")
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 2
    youtube = _platform(body, "youtube")
    assert youtube["analyzed_post_count"] == 2
    [rec] = _recs(youtube)
    assert (rec["sample_count"], rec["average_engagement_rate"]) == (2, 20.0)
    assert [r["id"] for r in times_calls[0][0][0]] == ["p2", "p3"]
    assert habits_calls[0][0][0] == times_calls[0][0][0]
    assert habits_calls[0][1]["period_start"].isoformat() == "2026-12-02"
    assert habits_calls[0][1]["period_end"].isoformat() == "2026-12-03"


def test_omitted_bounds_are_inferred_from_the_analysed_posts(client, db):
    db.tables["posts"] = [_rated(f"p{n}", ACC_YT_A, n, 10) for n in range(1, 5)]

    only_start = _get(client, period_start="2026-12-02").json()
    only_end = _get(client, period_end="2026-12-02").json()

    assert only_start["posting_habits"]["frequency"]["total_published_posts"] == 3
    assert (only_start["period_start"], only_start["period_end"]) == ("2026-12-02", "2026-12-04")
    assert only_end["posting_habits"]["frequency"]["total_published_posts"] == 2
    assert (only_end["period_start"], only_end["period_end"]) == ("2026-12-01", "2026-12-02")


def test_same_day_period_is_valid(client, db):
    db.tables["posts"] = [_rated("p1", ACC_YT_A, 2, 10)]

    response = _get(client, period_start="2026-12-02", period_end="2026-12-02")

    assert response.status_code == 200
    assert response.json()["posting_habits"]["frequency"]["total_published_posts"] == 1


# --- 8. Timezone handling --------------------------------------------------------


@pytest.mark.parametrize(
    "name,hour,local_date",
    [
        ("Asia/Kolkata", 1, "2026-12-02"),  # 20:00Z is 01:30 next day
        ("UTC", 20, "2026-12-01"),
        ("America/New_York", 15, "2026-12-01"),
    ],
)
def test_timezone_controls_posting_hour_and_period(client, db, name, hour, local_date):
    db.tables["posts"] = [_rated("p1", ACC_YT_A, 1, 10, hour=20)]

    body = _get(client, timezone=name, min_sample_size=1).json()

    assert body["timezone"] == name
    assert body["period_start"] == body["period_end"] == local_date
    [rec] = _recs(_platform(body, "youtube"))
    assert rec["hour"] == hour


def test_period_bounds_use_the_local_calendar_date(client, db):
    db.tables["posts"] = [
        _post(
            "p1", ACC_YT_A, "2026-12-03T18:29:00+00:00", [_snapshot(views=100, likes=10)]
        ),  # 23:59 IST Dec 3
        _post(
            "p2", ACC_YT_A, "2026-12-03T18:30:00+00:00", [_snapshot(views=100, likes=20)]
        ),  # 00:00 IST Dec 4
    ]

    def total(**params):
        body = _get(client, min_sample_size=1, **params).json()
        return body["posting_habits"]["frequency"]["total_published_posts"]

    assert total(period_end="2026-12-03") == 1
    assert total(period_start="2026-12-04") == 1
    assert total(timezone="UTC", period_end="2026-12-03") == 2
    assert total(timezone="UTC", period_start="2026-12-04") == 0


def test_min_sample_size_is_applied_and_reported(client, db):
    db.tables["posts"] = [_rated("p1", ACC_YT_A, 1, 10), _rated("p2", ACC_YT_A, 2, 10)]

    default = _get(client).json()["posting_times"]
    relaxed = _get(client, min_sample_size=2).json()["posting_times"]

    assert default["minimum_sample_size"] == 3
    assert default["status"] == "insufficient_data"
    assert default["reason"] == "no_platform_has_sufficient_data"
    assert relaxed["minimum_sample_size"] == 2
    assert relaxed["status"] == "ok"


# --- 9, 10, 11. Validation -------------------------------------------------------


@pytest.mark.parametrize("name", ["Mars/Olympus", "../../etc/passwd"])
def test_invalid_timezone_is_rejected(client, db, name):
    response = _get(client, timezone=name)

    assert response.status_code == 422
    assert "timezone" in response.json()["detail"].lower()
    assert db.calls == []


def test_period_start_after_period_end_is_rejected(client, db):
    response = _get(client, period_start="2026-12-10", period_end="2026-12-01")

    assert response.status_code == 422
    assert db.calls == []


@pytest.mark.parametrize("params", [{"period_start": "2026-13-45"}, {"period_end": "yesterday"}])
def test_malformed_dates_are_rejected(client, params):
    assert _get(client, **params).status_code == 422


@pytest.mark.parametrize("value", ["0", "-1", "x", "1.5"])
def test_invalid_min_sample_size_is_rejected(client, db, value):
    response = _get(client, min_sample_size=value)

    assert response.status_code == 422
    assert db.calls == []


# --- 12 and 13. Authorization and authentication ---------------------------------


def test_non_member_receives_403_without_any_data_access(client, db):
    db.tables["posts"] = [_rated("b1", ACC_TT_B, 1, 90)]

    response = _get(client, workspace_id=WS_B)

    assert response.status_code == 403
    assert db.calls == []
    assert "tiktok" not in response.text


def test_unauthenticated_request_is_rejected(client):
    app.dependency_overrides.clear()

    assert _get(client).status_code == 401


def test_invalid_workspace_id_is_a_validation_error(client):
    response = client.get("/api/v1/workspaces/not-a-uuid/analytics/habits")

    assert response.status_code == 422


# --- 14. Failures ----------------------------------------------------------------


@pytest.mark.parametrize("stage", ["social_accounts", "posts"])
@pytest.mark.parametrize(
    "error",
    [
        APIError(
            {
                "message": "key sb_secret_123 rejected",
                "code": "XX000",
                "hint": None,
                "details": None,
            }
        ),
        httpx.ConnectError("connect failed for sb_secret_123"),
    ],
)
def test_database_errors_return_generic_503(client, db, stage, error):
    db.tables["posts"] = [_rated("p1", ACC_YT_A, 1, 10)]
    db.fail_on = stage
    db.error = error

    response = _get(client)

    assert response.status_code == 503
    assert response.json() == {"detail": "Could not load posting analytics."}
    assert "sb_secret_123" not in response.text


def test_configuration_failure_returns_generic_503(client, monkeypatch):
    def broken():
        raise RuntimeError("service key sb_secret_123 is wrong")

    monkeypatch.setattr(analytics_api, "get_supabase_client", broken)

    response = _get(client)

    assert response.status_code == 503
    assert "sb_secret_123" not in response.text


# --- 15. Serialization, insufficient data, and no leaked fields -------------------


@pytest.mark.parametrize(
    "snapshots,reason",
    [
        ([_snapshot(views=0, likes=5)], "no_usable_denominator"),
        ([], "no_valid_metric_snapshots"),
        ([_snapshot(views=100, likes=-1)], "no_valid_metric_snapshots"),
    ],
)
def test_insufficient_data_statuses_and_reasons_are_preserved(client, db, snapshots, reason):
    db.tables["posts"] = [_post("p1", ACC_YT_A, "2026-12-01T04:00:00+00:00", snapshots)]

    body = _get(client, min_sample_size=1).json()

    times = body["posting_times"]
    assert times["status"] == "insufficient_data"
    assert times["reason"] == "no_platform_has_sufficient_data"
    youtube = _platform(body, "youtube")
    assert youtube["status"] == "insufficient_data"
    assert youtube["reason"] == reason
    assert youtube["comparison_groups"] == []
    assert body["posting_habits"]["frequency"]["total_published_posts"] == 1


def test_response_is_json_serializable_and_exposes_no_internal_fields(client, db):
    db.tables["posts"] = [
        _rated("p1", ACC_YT_A, 1, 10) | {"content": "private caption", "access_token": "tok-post"},
        _rated("p2", ACC_IG_A, 2, 20),
    ]

    response = _get(client, min_sample_size=1)

    assert response.headers["content-type"].startswith("application/json")
    body = json.loads(response.text)
    json.dumps(body, allow_nan=False)
    assert set(body) == RESPONSE_KEYS

    for leaked in ("private caption", "tok-post", "tok-a1", "tok-a2"):
        assert leaked not in response.text

    def keys(node):
        # Exact key names only: "content_type_mix" is a legitimate field.
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    assert {"content", "access_token"}.isdisjoint(keys(body))


# --- 16. Strategy endpoint -------------------------------------------------------

STRATEGY_RESPONSE_KEYS = {
    "workspace_id",
    "timezone",
    "period_start",
    "period_end",
    "analysis",
    "explanation_status",
    "explanation",
}
# Three complete Monday-to-Sunday weeks.
STRATEGY_PERIOD = {"period_start": "2026-11-02", "period_end": "2026-11-22"}


def _get_strategy(client, workspace_id=WS_A, **params):
    return client.get(f"/api/v1/workspaces/{workspace_id}/analytics/strategy", params=params)


def _explanation_for(analysis):
    data = analysis.to_dict()
    return StrategyExplanation(
        summary="Mocked summary.",
        findings=[
            FindingExplanation(finding_id=finding["id"], explanation="Mocked finding.")
            for group in ("strengths", "weaknesses")
            for finding in data[group]
        ],
        actions=[
            ActionExplanation(action_id=action["id"], explanation="Mocked action.")
            for action in data["actions"]
        ],
    ).check_against(data)


def _mock_agent(monkeypatch, error=None):
    """Replace the strategy agent; returns the analyses it was called with."""
    calls = []

    async def fake_generate(analysis, *, workspace_id=None):
        calls.append(analysis)
        if error is not None:
            raise error
        return _explanation_for(analysis)

    monkeypatch.setattr(analytics_api, "generate_strategy_explanation", fake_generate)
    return calls


def _as_json(analysis):
    return json.loads(json.dumps(analysis.to_dict()))


def _strategy_rows():
    """Week 1: three 04:00Z posts. Week 2: none. Week 3: three 14:00Z posts."""
    return [
        _post(
            f"s{day}",
            ACC_YT_A,
            f"2026-11-{day:02d}T{hour:02d}:00:00+00:00",
            [_snapshot(views=100, likes=likes, comments=0, shares=0)],
        )
        for days, hour, likes in (((2, 3, 4), 4, 10), ((16, 17, 18), 14, 5))
        for day in days
    ]


def test_strategy_returns_full_analysis_and_explanation(client, db, monkeypatch):
    calls = _mock_agent(monkeypatch)
    db.tables["posts"] = _strategy_rows()

    response = _get_strategy(client, **STRATEGY_PERIOD)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == STRATEGY_RESPONSE_KEYS
    assert body["workspace_id"] == WS_A
    assert body["timezone"] == "Asia/Kolkata"
    assert {key: body[key] for key in STRATEGY_PERIOD} == STRATEGY_PERIOD

    [analysis] = calls
    assert body["analysis"] == _as_json(analysis)
    assert body["analysis"]["status"] == "ok"
    assert [f["id"] for f in body["analysis"]["strengths"]] == [
        "strength.weekly_volume_up",
        "strength.leading_posting_hour.youtube.views",
    ]
    assert [f["id"] for f in body["analysis"]["weaknesses"]] == ["weakness.inactive_weeks"]
    assert [(a["id"], a["rank"]) for a in body["analysis"]["actions"]] == [
        ("action.fill_inactive_weeks", 1),
        ("action.test_posting_hour.youtube.views", 2),
    ]
    assert body["analysis"]["limitations"]
    assert all(a["evidence"] for a in body["analysis"]["actions"])

    assert body["explanation_status"] == "ok"
    assert body["explanation"] == _explanation_for(analysis).model_dump()


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("provider key sb_secret_123 rejected"),
        ValueError("invalid output containing sb_secret_123"),
    ],
)
def test_strategy_llm_failure_keeps_the_analysis(client, db, monkeypatch, caplog, error):
    calls = _mock_agent(monkeypatch, error=error)
    db.tables["posts"] = _strategy_rows()

    response = _get_strategy(client, **STRATEGY_PERIOD)

    assert response.status_code == 200
    body = response.json()
    [analysis] = calls
    assert body["analysis"] == _as_json(analysis)
    assert body["analysis"]["actions"]
    assert body["explanation_status"] == "unavailable"
    assert body["explanation"] is None
    assert type(error).__name__ in caplog.text
    assert "sb_secret_123" not in response.text
    assert "sb_secret_123" not in caplog.text


def test_strategy_non_member_is_rejected_without_data_or_llm_access(client, db, monkeypatch):
    calls = _mock_agent(monkeypatch)

    response = _get_strategy(client, workspace_id=WS_B)

    assert response.status_code == 403
    assert db.calls == []
    assert calls == []


def test_strategy_never_includes_another_workspaces_posts(client, db, monkeypatch):
    calls = _mock_agent(monkeypatch)
    db.ignore_in_filter = True  # simulate a query that failed to restrict rows
    db.tables["posts"] = [
        _rated("a1", ACC_YT_A, 1, 10),
        _rated("b1", ACC_TT_B, 1, 90, hour=20),
        _rated("b2", ACC_TT_B, 2, 90, hour=20),
    ]

    response = _get_strategy(client, min_sample_size=1)

    assert response.status_code == 200
    assert "tiktok" not in response.text
    assert "tiktok" not in json.dumps(_as_json(calls[0]))
    [limitation] = [
        item
        for item in response.json()["analysis"]["limitations"]
        if item["code"] == "habits_not_split_by_platform"
    ]
    assert limitation["evidence"][0]["value"] == 1  # only workspace A's post


@pytest.mark.parametrize(
    "params",
    [
        {"timezone": "Mars/Olympus"},
        {"period_start": "2026-12-10", "period_end": "2026-12-01"},
        {"min_sample_size": "0"},
        {"min_sample_size": "x"},
    ],
)
def test_strategy_invalid_parameters_are_rejected(client, db, monkeypatch, params):
    calls = _mock_agent(monkeypatch)

    response = _get_strategy(client, **params)

    assert response.status_code == 422
    assert db.calls == []
    assert calls == []


def test_strategy_response_is_json_safe_and_exposes_no_internal_fields(client, db, monkeypatch):
    _mock_agent(monkeypatch)
    rows = _strategy_rows()
    rows[0] |= {"content": "private caption", "access_token": "tok-post"}
    db.tables["posts"] = rows

    response = _get_strategy(client, **STRATEGY_PERIOD)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = json.loads(response.text)
    json.dumps(body, allow_nan=False)

    for leaked in ("private caption", "tok-post", "tok-a1", "tok-a2", ACC_YT_A, ACC_IG_A):
        assert leaked not in response.text

    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    forbidden = {"content", "access_token", "post_metrics", "social_account_id"}
    assert forbidden.isdisjoint(keys(body))


# --- Post Diagnosis API ----------------------------------------------------------

DIAGNOSIS_POST = "cccccccc-0000-0000-0000-000000000001"
DIAGNOSIS_PEER_1 = "cccccccc-0000-0000-0000-000000000002"
DIAGNOSIS_PEER_2 = "cccccccc-0000-0000-0000-000000000003"
DIAGNOSIS_PEER_3 = "cccccccc-0000-0000-0000-000000000004"

DIAGNOSIS_RESPONSE_KEYS = {
    "observed_performance",
    "benchmark",
    "explaining_factors",
    "evidence",
    "corrective_actions",
    "confidence_indicator",
}


def _diagnosis_url(post_id=DIAGNOSIS_POST, workspace_id=WS_A):
    return f"/api/v1/workspaces/{workspace_id}/posts/{post_id}/diagnosis"


def _diagnosis_posts():
    """Build one target post and three comparable peer posts."""
    return [
        _post(
            DIAGNOSIS_POST,
            ACC_YT_A,
            "2026-12-01T04:00:00+00:00",
            [_snapshot(views=100, reach=80, impressions=120, likes=15, comments=5, shares=3)],
        ),
        _post(
            DIAGNOSIS_PEER_1,
            ACC_YT_A,
            "2026-12-02T04:00:00+00:00",
            [_snapshot(views=10, reach=8, impressions=12, likes=2, comments=1, shares=0)],
        ),
        _post(
            DIAGNOSIS_PEER_2,
            ACC_YT_A,
            "2026-12-03T04:00:00+00:00",
            [_snapshot(views=20, reach=16, impressions=24, likes=4, comments=2, shares=1)],
        ),
        _post(
            DIAGNOSIS_PEER_3,
            ACC_YT_A,
            "2026-12-04T04:00:00+00:00",
            [_snapshot(views=30, reach=24, impressions=36, likes=6, comments=3, shares=2)],
        ),
    ]


def test_post_diagnosis_returns_all_required_fields(client, db):
    db.tables["posts"] = _diagnosis_posts()

    response = client.get(_diagnosis_url())

    assert response.status_code == 200

    body = response.json()

    assert set(body) == DIAGNOSIS_RESPONSE_KEYS
    assert body["observed_performance"]["views"] == 100
    assert body["benchmark"]["sample_size"] == 3
    assert body["confidence_indicator"] in {"low", "moderate", "high"}


def test_post_diagnosis_returns_404_for_missing_post(client, db):
    db.tables["posts"] = _diagnosis_posts()

    missing_post_id = "cccccccc-0000-0000-0000-000000000099"
    response = client.get(_diagnosis_url(missing_post_id))

    assert response.status_code == 404
    assert response.json() == {"detail": "Post not found."}


def test_post_diagnosis_never_exposes_another_workspaces_post(client, db):
    db.tables["posts"] = [
        _post(
            DIAGNOSIS_POST,
            ACC_TT_B,
            "2026-12-01T04:00:00+00:00",
            [_snapshot(views=999, likes=100)],
        )
    ]

    # Simulate a database response that ignores the account filter.
    db.ignore_in_filter = True

    response = client.get(_diagnosis_url())

    assert response.status_code == 404
    assert "999" not in response.text


@pytest.mark.parametrize("stage", ["social_accounts", "posts"])
def test_post_diagnosis_database_failure_returns_generic_503(client, db, stage):
    db.tables["posts"] = _diagnosis_posts()
    db.fail_on = stage
    db.error = httpx.ConnectError("connection failed")

    response = client.get(_diagnosis_url())

    assert response.status_code == 503
    assert response.json() == {"detail": "Could not load post diagnosis."}
