import asyncio
import json
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
from celery.exceptions import Retry
from cryptography.fernet import InvalidToken
from postgrest.exceptions import APIError

from app.adapters.errors import (
    AdapterAuthError,
    AdapterError,
    AdapterPermissionError,
    AdapterRateLimitError,
)
from app.core.config import settings
from app.core.crypto import TokenEncryptionConfigError
from app.services import youtube_sync as sync_service
from app.services.sync_jobs import dispatch_sync_jobs
from app.services.token_store import SocialAccountNotFoundError
from app.services.youtube_oauth import (
    OAuthConfigError,
    YouTubeOAuthError,
    YouTubeReauthorizationRequiredError,
)
from app.services.youtube_sync import (
    SyncJobError,
    _build_post_rows,
    classify_error,
    run_youtube_sync,
)
from app.workers import celery_app as celery_module
from app.workers import youtube_sync as worker_module
from app.workers.celery_app import DISPATCH_TASK_NAME, celery_app

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "platform"
SNAPSHOT = "2026-12-11T06:00:00+00:00"
ACTIVE = ("queued", "running", "retrying")


# --- in-memory Supabase fake ---------------------------------------------------


class FakeResult:
    def __init__(self, data):
        self.data = data


class FakeSupabase:
    """Just enough of the supabase-py query builder, with the real unique rules."""

    UNIQUE: ClassVar[dict] = {
        "posts": ("social_account_id", "platform_post_id"),
        "post_metrics": ("post_id", "recorded_at"),
    }
    DEFAULTS: ClassVar[dict] = {
        "sync_jobs": {
            "attempts": 0,
            "posts_synced": 0,
            "metrics_synced": 0,
            "error_code": None,
            "started_at": None,
            "finished_at": None,
        },
        "post_metrics": {"shares": 0, "reach": 0, "impressions": 0},
    }

    def __init__(self):
        self.tables = {"social_accounts": [], "posts": [], "post_metrics": [], "sync_jobs": []}
        self._ids = count(1)

    def table(self, name):
        return FakeQuery(self, name)

    def insert(self, name, row):
        new = {**self.DEFAULTS.get(name, {}), **row}
        new.setdefault("id", f"{name}-{next(self._ids)}")
        if name == "sync_jobs":
            new.setdefault("created_at", datetime.now(UTC).isoformat())
            if new.get("status") in ACTIVE and any(
                r["social_account_id"] == new["social_account_id"] and r["status"] in ACTIVE
                for r in self.tables[name]
            ):
                raise APIError(
                    {
                        "message": "duplicate key value violates unique constraint",
                        "code": "23505",
                        "hint": None,
                        "details": None,
                    }
                )
        self.tables[name].append(new)
        return dict(new)

    def upsert(self, name, row, on_conflict):
        # Fails the test if the code targets a conflict key the database lacks.
        assert tuple(on_conflict.split(",")) == self.UNIQUE[name]
        key = self.UNIQUE[name]
        for existing in self.tables[name]:
            if all(existing.get(k) == row.get(k) for k in key):
                existing.update(row)
                return dict(existing)
        return self.insert(name, row)


class FakeQuery:
    def __init__(self, db, name):
        self.db = db
        self.name = name
        self.op = "select"
        self.payload = None
        self.on_conflict = None
        self.filters = []
        self._limit = None
        self._negate = False

    def select(self, *_args):
        self.op = "select"
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def upsert(self, payload, on_conflict=None):
        self.op, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def lt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r[col] < val)
        return self

    def lte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r[col] <= val)
        return self

    def gt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r[col] > val)
        return self

    def gte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r[col] >= val)
        return self

    @property
    def not_(self):
        self._negate = True
        return self

    def is_(self, col, _null):
        negate, self._negate = self._negate, False
        self.filters.append(lambda r: (r.get(col) is not None) if negate else (r.get(col) is None))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def _match(self, row):
        return all(f(row) for f in self.filters)

    def execute(self):
        rows = self.db.tables[self.name]
        if self.op == "select":
            found = [dict(r) for r in rows if self._match(r)]
            return FakeResult(found[: self._limit] if self._limit else found)
        if self.op == "update":
            out = []
            for r in rows:
                if self._match(r):
                    r.update(self.payload)
                    out.append(dict(r))
            return FakeResult(out)
        payloads = self.payload if isinstance(self.payload, list) else [self.payload]
        if self.op == "insert":
            return FakeResult([self.db.insert(self.name, p) for p in payloads])
        return FakeResult([self.db.upsert(self.name, p, self.on_conflict) for p in payloads])


# --- helpers --------------------------------------------------------------------


@pytest.fixture
def db():
    return FakeSupabase()


def add_account(db, account_id, workspace_id, platform="youtube", refresh="enc"):
    db.tables["social_accounts"].append(
        {
            "id": account_id,
            "workspace_id": workspace_id,
            "platform": platform,
            "refresh_token_enc": refresh,
        }
    )


def make_job(db, account_id="acct-1", workspace_id="ws-1", snapshot=SNAPSHOT, status="queued"):
    return db.insert(
        "sync_jobs",
        {
            "workspace_id": workspace_id,
            "social_account_id": account_id,
            "platform": "youtube",
            "status": status,
            "snapshot_at": snapshot,
            "scheduled_at": datetime.now(UTC).isoformat(),
        },
    )["id"]


def get_job(db, job_id):
    return next(j for j in db.tables["sync_jobs"] if j["id"] == job_id)


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text())


def patch_fetch(monkeypatch, outcomes, calls=None):
    """Replace the async fetch: each outcome is an exception or a (posts, metrics) tuple."""
    queue = list(outcomes)

    async def fake(account_id, limit):
        if calls is not None:
            calls.append((account_id, limit))
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(sync_service, "_fetch_youtube_data", fake)


def fixture_data():
    return load_fixture("youtube_posts.normalized.json"), load_fixture(
        "youtube_metrics.normalized.json"
    )


# --- dispatcher -----------------------------------------------------------------


def test_dispatch_queues_one_job_per_eligible_account(db):
    add_account(db, "acct-1", "ws-1")
    add_account(db, "acct-2", "ws-2")
    add_account(db, "acct-3", "ws-1", refresh=None)  # no refresh token stored
    add_account(db, "acct-4", "ws-1", platform="instagram")
    queued = []

    summary = dispatch_sync_jobs(db, enqueue=queued.append)

    assert summary == {"accounts": 2, "queued": 2, "skipped": 0, "failed": 0}
    jobs = db.tables["sync_jobs"]
    assert {(j["social_account_id"], j["workspace_id"]) for j in jobs} == {
        ("acct-1", "ws-1"),
        ("acct-2", "ws-2"),
    }
    assert all(j["status"] == "queued" and j["snapshot_at"] for j in jobs)
    assert sorted(queued) == sorted(j["id"] for j in jobs)


def test_dispatch_does_not_double_queue_an_account_with_an_active_job(db):
    add_account(db, "acct-1", "ws-1")
    queued = []

    dispatch_sync_jobs(db, enqueue=queued.append)
    second = dispatch_sync_jobs(db, enqueue=queued.append)

    assert second["queued"] == 0 and second["skipped"] == 1
    assert len(db.tables["sync_jobs"]) == 1
    assert len(queued) == 1


def test_dispatch_skips_recently_synced_accounts(db):
    add_account(db, "acct-fresh", "ws-1")
    add_account(db, "acct-old", "ws-1")
    now = datetime.now(UTC)
    for account, age in (("acct-fresh", timedelta(minutes=10)), ("acct-old", timedelta(hours=3))):
        job_id = make_job(db, account_id=account, status="succeeded")
        get_job(db, job_id)["finished_at"] = (now - age).isoformat()

    queued = []
    summary = dispatch_sync_jobs(db, enqueue=queued.append)

    assert summary["queued"] == 1 and summary["skipped"] == 1
    new_job = next(j for j in db.tables["sync_jobs"] if j["status"] == "queued")
    assert new_job["social_account_id"] == "acct-old"


def test_dispatch_fails_stale_active_jobs_and_requeues(db):
    add_account(db, "acct-1", "ws-1")
    stale_id = make_job(db, status="running")
    get_job(db, stale_id)["created_at"] = (datetime.now(UTC) - timedelta(hours=3)).isoformat()

    summary = dispatch_sync_jobs(db, enqueue=lambda job_id: None)

    stale = get_job(db, stale_id)
    assert stale["status"] == "failed" and stale["error_code"] == "timed_out"
    assert stale["finished_at"]
    assert summary["queued"] == 1


def test_dispatch_marks_job_failed_when_enqueue_fails_without_leaking_details(db):
    add_account(db, "acct-1", "ws-1")

    def broken(_job_id):
        raise RuntimeError("broker down: redis://user:hunter2@host")

    summary = dispatch_sync_jobs(db, enqueue=broken)

    job = db.tables["sync_jobs"][0]
    assert summary["failed"] == 1 and summary["queued"] == 0
    assert job["status"] == "failed" and job["error_code"] == "enqueue_failed"
    assert "hunter2" not in json.dumps(db.tables["sync_jobs"])


# --- per-account execution -------------------------------------------------------


def test_successful_sync_persists_posts_and_metrics(db, monkeypatch):
    posts, metrics = fixture_data()
    job_id = make_job(db)
    calls = []
    patch_fetch(monkeypatch, [(posts, metrics)], calls)

    assert worker_module.execute_sync_job(db, job_id, retries=0, max_retries=5) is None

    job = get_job(db, job_id)
    assert job["status"] == "succeeded" and job["attempts"] == 1
    assert job["posts_synced"] == 2 and job["metrics_synced"] == 2
    assert job["started_at"] and job["finished_at"] and job["error_code"] is None
    assert calls == [("acct-1", settings.youtube_sync_post_limit)]

    stored = db.tables["posts"]
    assert {p["platform_post_id"] for p in stored} == {"AbCdEfGhIjK", "LmNoPqRsTuV"}
    assert all(p["social_account_id"] == "acct-1" and p["post_type"] == "video" for p in stored)
    launch = next(p for p in stored if p["platform_post_id"] == "AbCdEfGhIjK")
    assert launch["content"] == "Launch day recap\n\nWhat we shipped this week."
    assert launch["published_at"] == "2026-12-01T09:30:00Z"
    assert launch["status"] == "published"
    assert all(m["recorded_at"] == SNAPSHOT for m in db.tables["post_metrics"])


def test_youtube_sync_marks_only_verified_public_posts_published():
    rows = _build_post_rows(
        "acct-1",
        [
            {
                "id": "public-video",
                "title": "Public",
                "published_at": "2026-12-01T00:00:00Z",
                "publication_verified": True,
                "publication_status": "published",
                "visibility": "public",
            },
            {
                "id": "unknown-video",
                "title": "Unknown",
                "published_at": "2026-12-01T00:00:00Z",
            },
        ],
    )

    assert rows[0]["status"] == "published"
    assert "status" not in rows[1]


def test_unsafe_youtube_sync_upsert_does_not_downgrade_published_post(db, monkeypatch):
    db.tables["posts"].append(
        {
            "id": "existing-post",
            "social_account_id": "acct-1",
            "platform_post_id": "video-1",
            "status": "published",
        }
    )
    job_id = make_job(db)
    patch_fetch(
        monkeypatch,
        [
            (
                [
                    {
                        "id": "video-1",
                        "title": "Unknown current state",
                        "published_at": "2026-12-01T00:00:00Z",
                    }
                ],
                {},
            )
        ],
    )

    run_youtube_sync(db, get_job(db, job_id))

    assert db.tables["posts"][0]["status"] == "published"


def test_unavailable_metric_counts_become_zero(db, monkeypatch):
    posts, metrics = fixture_data()
    metrics["LmNoPqRsTuV"]["views"] = -7  # negative values are clamped, not stored
    job_id = make_job(db)
    patch_fetch(monkeypatch, [(posts, metrics)])

    worker_module.execute_sync_job(db, job_id, 0, 5)

    by_post = {p["id"]: p["platform_post_id"] for p in db.tables["posts"]}
    rows = {by_post[m["post_id"]]: m for m in db.tables["post_metrics"]}
    assert (rows["AbCdEfGhIjK"]["views"], rows["AbCdEfGhIjK"]["likes"]) == (1520, 87)
    hidden = rows["LmNoPqRsTuV"]
    assert (hidden["views"], hidden["likes"], hidden["comments"]) == (0, 0, 0)
    assert hidden["metric_snapshot"]["availability"]["views"] == "unavailable"
    assert hidden["metric_snapshot"]["availability"]["likes"] == "unavailable"
    assert hidden["metric_snapshot"]["values"]["likes"] is None
    assert all(m[k] >= 0 for m in db.tables["post_metrics"] for k in ("views", "likes", "comments"))


def test_posts_without_metrics_are_still_stored(db, monkeypatch):
    posts, metrics = fixture_data()
    del metrics["LmNoPqRsTuV"]  # deleted or private: YouTube returns no statistics
    job_id = make_job(db)
    patch_fetch(monkeypatch, [(posts, metrics)])

    worker_module.execute_sync_job(db, job_id, 0, 5)

    assert len(db.tables["posts"]) == 2
    assert len(db.tables["post_metrics"]) == 1
    assert get_job(db, job_id)["metrics_synced"] == 1


def test_repeating_the_same_job_does_not_duplicate_rows(db, monkeypatch):
    posts, metrics = fixture_data()
    job_id = make_job(db)
    patch_fetch(monkeypatch, [(posts, metrics)])
    job = get_job(db, job_id)

    run_youtube_sync(db, job)
    run_youtube_sync(db, job)

    assert len(db.tables["posts"]) == 2
    assert len(db.tables["post_metrics"]) == 2


def test_a_later_scheduled_run_reuses_posts_and_adds_new_snapshots(db, monkeypatch):
    posts, metrics = fixture_data()
    first = make_job(db, snapshot="2026-12-11T06:00:00+00:00", status="succeeded")
    second = make_job(db, snapshot="2026-12-11T12:00:00+00:00")
    patch_fetch(monkeypatch, [(posts, metrics)])

    run_youtube_sync(db, get_job(db, first))
    run_youtube_sync(db, get_job(db, second))

    assert len(db.tables["posts"]) == 2
    assert {m["recorded_at"] for m in db.tables["post_metrics"]} == {
        "2026-12-11T06:00:00+00:00",
        "2026-12-11T12:00:00+00:00",
    }
    assert len(db.tables["post_metrics"]) == 4


def test_empty_result_succeeds_with_zero_counts(db, monkeypatch):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [([], {})])

    worker_module.execute_sync_job(db, job_id, 0, 5)

    job = get_job(db, job_id)
    assert job["status"] == "succeeded" and job["posts_synced"] == 0 and job["metrics_synced"] == 0


def test_finished_job_is_not_run_again(db, monkeypatch):
    job_id = make_job(db, status="succeeded")
    get_job(db, job_id)["finished_at"] = SNAPSHOT
    calls = []
    patch_fetch(monkeypatch, [([], {})], calls)

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is None
    assert calls == []
    assert get_job(db, job_id)["attempts"] == 0


# --- retries and failures ---------------------------------------------------------


@pytest.mark.parametrize("retries", range(9))
def test_backoff_delay_grows_with_jitter_and_is_capped(retries):
    ceiling = min(
        settings.youtube_sync_retry_backoff_max_seconds,
        settings.youtube_sync_retry_backoff_seconds * 2**retries,
    )
    for _ in range(20):
        assert ceiling / 2 <= worker_module.backoff_delay(retries) <= ceiling


def test_retryable_error_marks_job_retrying_and_returns_a_delay(db, monkeypatch):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [AdapterRateLimitError("quota")])

    delay = worker_module.execute_sync_job(db, job_id, retries=1, max_retries=5)

    ceiling = min(
        settings.youtube_sync_retry_backoff_max_seconds,
        settings.youtube_sync_retry_backoff_seconds * 2**0,
    )
    assert ceiling / 2 <= delay <= ceiling
    job = get_job(db, job_id)
    assert job["status"] == "retrying" and job["error_code"] == "rate_limited"
    assert job["attempts"] == 1 and job["finished_at"] is None


def test_retry_reuses_the_jobs_original_snapshot_time(db, monkeypatch):
    posts, metrics = fixture_data()
    job_id = make_job(db, snapshot=SNAPSHOT)
    patch_fetch(monkeypatch, [AdapterRateLimitError("x"), (posts, metrics)])

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is not None
    retry_at = datetime.fromisoformat(get_job(db, job_id)["scheduled_at"])
    monkeypatch.setattr(worker_module, "utcnow", lambda: retry_at)
    assert worker_module.execute_sync_job(db, job_id, 1, 5) is None

    job = get_job(db, job_id)
    assert job["status"] == "succeeded" and job["attempts"] == 2
    assert job["error_code"] is None and job["snapshot_at"] == SNAPSHOT
    assert {m["recorded_at"] for m in db.tables["post_metrics"]} == {SNAPSHOT}


def test_job_fails_when_retries_are_exhausted(db, monkeypatch):
    job_id = make_job(db)
    get_job(db, job_id)["attempts"] = 5
    patch_fetch(monkeypatch, [AdapterRateLimitError("x")])

    assert worker_module.execute_sync_job(db, job_id, retries=5, max_retries=5) is None

    job = get_job(db, job_id)
    assert job["status"] == "failed" and job["error_code"] == "rate_limited"
    assert job["finished_at"] and job["attempts"] == 6


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (YouTubeReauthorizationRequiredError("x"), "reauthorization_required"),
        (AdapterPermissionError("x"), "permission_denied"),
        (AdapterAuthError("x"), "auth_failed"),
    ],
)
def test_terminal_errors_fail_immediately_without_retry(db, monkeypatch, error, code):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [error])

    assert worker_module.execute_sync_job(db, job_id, retries=0, max_retries=5) is None

    job = get_job(db, job_id)
    assert job["status"] == "failed" and job["error_code"] == code and job["finished_at"]
    assert job["attempts"] == 1


def test_error_text_never_reaches_the_job_row(db, monkeypatch):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [RuntimeError("Authorization: Bearer ya29.super-secret")])

    worker_module.execute_sync_job(db, job_id, 0, 5)

    job = get_job(db, job_id)
    assert job["status"] == "failed" and job["error_code"] == "internal_error"
    assert "ya29" not in json.dumps(db.tables["sync_jobs"])


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (AdapterRateLimitError("x"), "rate_limited", True),
        (AdapterError("x"), "youtube_unavailable", True),
        (YouTubeOAuthError("x"), "token_refresh_failed", True),
        (httpx.ConnectError("x"), "network_error", True),
        (
            APIError({"message": "x", "code": "500", "hint": None, "details": None}),
            "database_error",
            True,
        ),
        (YouTubeReauthorizationRequiredError("x"), "reauthorization_required", False),
        (AdapterPermissionError("x"), "permission_denied", False),
        (AdapterAuthError("x"), "auth_failed", False),
        (TokenEncryptionConfigError("x"), "server_configuration_error", False),
        (InvalidToken(), "server_configuration_error", False),
        (OAuthConfigError("x"), "server_configuration_error", False),
        (SocialAccountNotFoundError("x"), "account_not_found", False),
        (RuntimeError("secret"), "internal_error", False),
        (KeyError("x"), "internal_error", False),
    ],
)
def test_error_classification(error, code, retryable):
    result = classify_error(error)
    assert (result.code, result.retryable) == (code, retryable)


# --- token handling around the adapter ---------------------------------------------


def install_adapter(monkeypatch, valid_tokens, posts=None, metrics=None):
    used = []

    class Adapter:
        async def fetch_posts(self, access_token, *, limit=25, cursor=None, since=None):
            used.append(access_token)
            if access_token not in valid_tokens:
                raise AdapterAuthError("rejected")
            return posts or []

        async def fetch_metrics(self, access_token, post_ids):
            return metrics or {}

    monkeypatch.setattr(sync_service, "YouTubeAdapter", Adapter)
    return used


def patch_tokens(monkeypatch, refreshed="new-token"):
    refresh_calls = []

    async def fake_get(account_id):
        return {"access": "old-token", "refresh": "stored-refresh"}

    async def fake_refresh(account_id):
        refresh_calls.append(account_id)
        return refreshed

    monkeypatch.setattr(sync_service, "get_tokens_for_adapter", fake_get)
    monkeypatch.setattr(sync_service, "refresh_and_store_tokens", fake_refresh)
    return refresh_calls


def test_expired_access_token_is_refreshed_once_and_retried(monkeypatch):
    posts, metrics = fixture_data()
    used = install_adapter(monkeypatch, {"new-token"}, posts, metrics)
    refresh_calls = patch_tokens(monkeypatch)

    result = asyncio.run(sync_service._fetch_youtube_data("acct-1", 50))

    assert result == (posts, metrics)
    assert used == ["old-token", "new-token"]
    assert refresh_calls == ["acct-1"]


def test_valid_access_token_is_not_refreshed(monkeypatch):
    install_adapter(monkeypatch, {"old-token"})
    refresh_calls = patch_tokens(monkeypatch)

    asyncio.run(sync_service._fetch_youtube_data("acct-1", 50))

    assert refresh_calls == []


def test_second_auth_failure_after_refresh_is_not_retried_again(monkeypatch):
    used = install_adapter(monkeypatch, set())  # nothing is ever valid
    refresh_calls = patch_tokens(monkeypatch)

    with pytest.raises(AdapterAuthError):
        asyncio.run(sync_service._fetch_youtube_data("acct-1", 50))

    assert refresh_calls == ["acct-1"] and used == ["old-token", "new-token"]


def test_missing_stored_tokens_require_reauthorization(monkeypatch):
    async def fake_get(account_id):
        raise LookupError("No tokens stored for this account")

    monkeypatch.setattr(sync_service, "get_tokens_for_adapter", fake_get)

    with pytest.raises(SyncJobError) as exc_info:
        asyncio.run(sync_service._fetch_youtube_data("acct-1", 50))

    assert exc_info.value.code == "reauthorization_required"
    assert exc_info.value.retryable is False


# --- Celery wiring -------------------------------------------------------------------


def test_sync_task_raises_retry_for_a_retryable_failure(db, monkeypatch):
    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: db)
    job_id = make_job(db)
    patch_fetch(monkeypatch, [AdapterRateLimitError("x")])

    with pytest.raises(Retry):
        worker_module.sync_youtube_account.run(job_id)

    assert get_job(db, job_id)["status"] == "retrying"


def test_sync_task_completes_without_retry_on_success(db, monkeypatch):
    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: db)
    job_id = make_job(db)
    patch_fetch(monkeypatch, [fixture_data()])

    assert worker_module.sync_youtube_account.run(job_id) is None
    assert get_job(db, job_id)["status"] == "succeeded"


def test_dispatch_task_enqueues_sync_tasks(db, monkeypatch):
    add_account(db, "acct-1", "ws-1")
    sent = []
    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: db)
    monkeypatch.setattr(worker_module.sync_youtube_account, "delay", sent.append)

    summary = worker_module.dispatch_youtube_syncs.run()

    assert summary["queued"] == 1
    assert sent == [db.tables["sync_jobs"][0]["id"]]


def test_beat_schedule_uses_the_configured_interval():
    entry = celery_app.conf.beat_schedule["dispatch-youtube-syncs"]
    assert entry["task"] == DISPATCH_TASK_NAME
    assert entry["schedule"] == float(settings.youtube_sync_dispatch_interval_seconds)


def test_tls_is_enabled_only_for_rediss_urls(monkeypatch):
    assert celery_module._ssl_options("redis://localhost:6379/0") is None
    options = celery_module._ssl_options("rediss://default:pw@example.upstash.io:6379")
    assert options == {"ssl_cert_reqs": celery_module.ssl.CERT_REQUIRED}

    monkeypatch.setattr(settings, "celery_redis_ssl_cert_reqs", "bogus")
    with pytest.raises(RuntimeError):
        celery_module._ssl_options("rediss://example.upstash.io:6379")
