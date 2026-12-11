"""Lease, heartbeat and recovery behaviour of sync jobs.

Uses a small in-memory Supabase fake with the real "one active job per account" rule.
Heartbeat logic is tested through ``beat()`` and an injectable clock, not timing.
"""

import time
from datetime import UTC, datetime, timedelta
from itertools import count

import httpx
import pytest
from postgrest.exceptions import APIError

from app.core.config import settings
from app.services import youtube_sync as sync_service
from app.services.sync_jobs import (
    LeaseHeartbeat,
    LeaseLostError,
    claim_job,
    create_job,
    dispatch_sync_jobs,
    fail_stale_jobs,
    mark_failed,
    mark_retrying,
    mark_succeeded,
    renew_lease,
    seconds_until_takeover,
    utcnow,
)
from app.services.youtube_oauth import (
    YouTubePermanentRefreshError,
    YouTubeReauthorizationRequiredError,
    YouTubeTransientRefreshError,
)
from app.services.youtube_sync import SyncJobError, SyncResult, run_youtube_sync
from app.workers import youtube_sync as worker_module

SNAPSHOT = "2026-12-11T06:00:00+00:00"
ACTIVE = ("queued", "running", "retrying")


@pytest.fixture(autouse=True)
def _lease_settings(monkeypatch):
    monkeypatch.setattr(settings, "youtube_sync_lease_seconds", 120)
    monkeypatch.setattr(settings, "youtube_sync_heartbeat_interval_seconds", 30)
    monkeypatch.setattr(settings, "youtube_sync_queued_timeout_seconds", 3600)
    monkeypatch.setattr(settings, "youtube_sync_stale_grace_seconds", 30)
    monkeypatch.setattr(settings, "youtube_sync_active_job_timeout_seconds", 7200)


# --- in-memory Supabase fake --------------------------------------------------


class FakeResult:
    def __init__(self, data):
        self.data = data


class FakeDB:
    def __init__(self):
        self.tables = {"social_accounts": [], "sync_jobs": [], "posts": [], "post_metrics": []}
        self._ids = count(1)
        self.update_error = None  # set to an exception to make every update fail

    def table(self, name):
        return FakeQuery(self, name)

    def insert(self, name, row):
        new = dict(row)
        if name == "sync_jobs":
            new = {
                "attempts": 0,
                "posts_synced": 0,
                "metrics_synced": 0,
                "error_code": None,
                "started_at": None,
                "finished_at": None,
                **new,
            }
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
        new.setdefault("id", f"{name}-{next(self._ids)}")
        self.tables[name].append(new)
        return dict(new)


class FakeQuery:
    def __init__(self, db, name):
        self.db, self.name = db, name
        self.op, self.payload = "select", None
        self.filters = []
        self._limit = None
        self._negate = False

    def select(self, *_a):
        self.op = "select"
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def upsert(self, payload, on_conflict=None):
        self.op, self.payload = "insert", payload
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

    def execute(self):
        rows = self.db.tables[self.name]

        def match(r):
            return all(f(r) for f in self.filters)

        if self.op == "select":
            found = [dict(r) for r in rows if match(r)]
            return FakeResult(found[: self._limit] if self._limit else found)
        if self.op == "update":
            if self.db.update_error is not None:
                raise self.db.update_error
            out = []
            for r in rows:
                if match(r):
                    r.update(self.payload)
                    out.append(dict(r))
            return FakeResult(out)
        payloads = self.payload if isinstance(self.payload, list) else [self.payload]
        return FakeResult([self.db.insert(self.name, p) for p in payloads])


# --- helpers --------------------------------------------------------------------


@pytest.fixture
def db():
    return FakeDB()


def iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


def add_account(db, account_id="acct-1", workspace_id="ws-1"):
    db.tables["social_accounts"].append(
        {
            "id": account_id,
            "workspace_id": workspace_id,
            "platform": "youtube",
            "refresh_token_enc": "enc",
        }
    )


def make_job(
    db,
    *,
    account="acct-1",
    status="queued",
    lease_in=None,
    owner=None,
    created_ago=timedelta(0),
):
    """lease_in: lease/pickup deadline relative to now (negative = already expired)."""
    row = {
        "workspace_id": "ws-1",
        "social_account_id": account,
        "platform": "youtube",
        "status": status,
        "snapshot_at": SNAPSHOT,
        "scheduled_at": iso(timedelta()),
        "created_at": iso(-created_ago),
        "lease_owner": owner,
        "lease_expires_at": iso(lease_in) if lease_in is not None else None,
    }
    return db.insert("sync_jobs", row)["id"]


def job_row(db, job_id):
    return next(j for j in db.tables["sync_jobs"] if j["id"] == job_id)


def patch_fetch(monkeypatch, outcomes, calls=None):
    queue = list(outcomes)

    async def fake(account_id, limit):
        if calls is not None:
            calls.append(account_id)
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(sync_service, "_fetch_youtube_data", fake)


POSTS = [{"id": "v1", "title": "T", "description": "D", "published_at": "2026-12-01T09:30:00Z"}]
METRICS = {"v1": {"views": 5, "likes": 2, "comments": 1}}


# --- stale-job handling: queued vs running/retrying ---------------------------------


def test_queued_job_is_judged_by_its_pickup_deadline_not_created_at(db):
    # Created 10 hours ago but still inside its pickup window: must not be failed.
    job_id = make_job(
        db, status="queued", lease_in=timedelta(minutes=30), created_ago=timedelta(hours=10)
    )

    assert fail_stale_jobs(db, utcnow()) == 0
    assert job_row(db, job_id)["status"] == "queued"


def test_queued_job_past_its_pickup_deadline_fails_with_queue_timeout(db):
    job_id = make_job(db, status="queued", lease_in=-timedelta(minutes=5))

    assert fail_stale_jobs(db, utcnow()) == 1

    job = job_row(db, job_id)
    assert job["status"] == "failed" and job["error_code"] == "queue_timeout"
    assert job["finished_at"] and job["lease_owner"] is None and job["lease_expires_at"] is None


def test_running_job_with_a_live_lease_is_never_failed_however_old(db):
    job_id = make_job(
        db,
        status="running",
        owner="w1",
        lease_in=timedelta(seconds=60),
        created_ago=timedelta(hours=12),
    )

    assert fail_stale_jobs(db, utcnow()) == 0
    assert job_row(db, job_id)["status"] == "running"


def test_running_job_with_an_expired_lease_fails_as_worker_lost(db):
    job_id = make_job(db, status="running", owner="dead", lease_in=-timedelta(minutes=10))

    assert fail_stale_jobs(db, utcnow()) == 1

    job = job_row(db, job_id)
    assert job["status"] == "failed" and job["error_code"] == "worker_lost"
    assert job["lease_owner"] is None and job["finished_at"]


def test_expired_lease_inside_the_grace_window_is_left_alone(db):
    # Expired 10s ago; grace is 30s, so clock skew cannot get a live worker failed.
    job_id = make_job(db, status="running", owner="w1", lease_in=-timedelta(seconds=10))

    assert fail_stale_jobs(db, utcnow()) == 0
    assert job_row(db, job_id)["status"] == "running"


def test_retrying_job_is_judged_by_its_pickup_deadline(db):
    waiting = make_job(
        db,
        account="a1",
        status="retrying",
        lease_in=timedelta(minutes=20),
        created_ago=timedelta(hours=5),
    )
    lost = make_job(db, account="a2", status="retrying", lease_in=-timedelta(minutes=5))

    assert fail_stale_jobs(db, utcnow()) == 1

    assert job_row(db, waiting)["status"] == "retrying"
    assert (
        job_row(db, lost)["status"] == "failed" and job_row(db, lost)["error_code"] == "worker_lost"
    )


def test_legacy_jobs_without_a_lease_fall_back_to_created_at(db):
    old = make_job(db, account="a1", status="running", created_ago=timedelta(hours=3))
    fresh = make_job(db, account="a2", status="running", created_ago=timedelta(minutes=5))

    assert fail_stale_jobs(db, utcnow()) == 1

    assert job_row(db, old)["error_code"] == "timed_out"
    assert job_row(db, fresh)["status"] == "running"


def test_finished_jobs_are_never_touched_by_recovery(db):
    job_id = make_job(db, status="succeeded", lease_in=-timedelta(hours=1))

    assert fail_stale_jobs(db, utcnow()) == 0
    assert job_row(db, job_id)["status"] == "succeeded"


# --- dispatcher cannot overlap workers --------------------------------------------


def test_created_jobs_get_a_pickup_deadline(db):
    now = utcnow()

    job_id = create_job(db, workspace_id="ws-1", social_account_id="acct-1", now=now)

    deadline = datetime.fromisoformat(job_row(db, job_id)["lease_expires_at"])
    assert deadline == now + timedelta(seconds=settings.youtube_sync_queued_timeout_seconds)


def test_dispatch_never_starts_a_second_job_while_a_worker_holds_a_live_lease(db):
    add_account(db)
    running = make_job(
        db,
        status="running",
        owner="w1",
        lease_in=timedelta(seconds=90),
        created_ago=timedelta(hours=3),
    )
    queued = []

    summary = dispatch_sync_jobs(db, enqueue=queued.append)

    assert summary["queued"] == 0 and summary["skipped"] == 1
    assert queued == [] and len(db.tables["sync_jobs"]) == 1
    assert job_row(db, running)["status"] == "running"


def test_dispatch_recovers_a_crashed_workers_account(db):
    add_account(db)
    dead = make_job(db, status="running", owner="dead", lease_in=-timedelta(minutes=10))
    queued = []

    summary = dispatch_sync_jobs(db, enqueue=queued.append)

    assert job_row(db, dead)["error_code"] == "worker_lost"
    assert summary["queued"] == 1 and len(queued) == 1
    assert sum(1 for j in db.tables["sync_jobs"] if j["status"] in ACTIVE) == 1


def test_enqueue_error_never_fails_a_job_a_worker_already_claimed(db):
    add_account(db)

    def enqueue(job_id):
        claim_job(db, job_id, "w1", 1, utcnow())  # the broker delivered it anyway
        raise RuntimeError("broker timed out after publishing")

    summary = dispatch_sync_jobs(db, enqueue=enqueue)

    job = db.tables["sync_jobs"][0]
    assert job["status"] == "running" and job["lease_owner"] == "w1"
    assert summary["failed"] == 1


# --- claiming ---------------------------------------------------------------------


def test_claim_moves_a_queued_job_to_running_with_a_lease(db):
    job_id = make_job(db)
    now = utcnow()

    claimed = claim_job(db, job_id, "w1", 1, now)

    assert claimed is not None and claimed["snapshot_at"] == SNAPSHOT
    job = job_row(db, job_id)
    assert (job["status"], job["attempts"], job["lease_owner"]) == ("running", 1, "w1")
    assert datetime.fromisoformat(job["lease_expires_at"]) == now + timedelta(seconds=120)
    assert job["started_at"] == now.isoformat() and job["heartbeat_at"] == now.isoformat()


def test_a_second_worker_cannot_claim_a_job_with_a_live_lease(db):
    job_id = make_job(db)
    assert claim_job(db, job_id, "w1", 1, utcnow()) is not None

    assert claim_job(db, job_id, "w2", 1, utcnow()) is None
    assert job_row(db, job_id)["lease_owner"] == "w1"


def test_claim_takes_over_a_job_whose_lease_expired(db):
    job_id = make_job(db, status="running", owner="dead", lease_in=-timedelta(minutes=10))

    assert claim_job(db, job_id, "w2", 2, utcnow()) is not None
    assert job_row(db, job_id)["lease_owner"] == "w2"


def test_claim_does_not_take_over_within_the_grace_window(db):
    make_job(db, status="running", owner="w1", lease_in=-timedelta(seconds=10))
    job_id = db.tables["sync_jobs"][0]["id"]

    assert claim_job(db, job_id, "w2", 2, utcnow()) is None


def test_claim_picks_up_a_retrying_job_and_refuses_finished_ones(db):
    retrying = make_job(db, account="a1", status="retrying", lease_in=timedelta(minutes=5))
    done = make_job(db, account="a2", status="succeeded")

    assert claim_job(db, retrying, "w1", 2, utcnow()) is not None
    assert claim_job(db, done, "w1", 1, utcnow()) is None
    assert job_row(db, done)["status"] == "succeeded"


def test_seconds_until_takeover(db):
    now = utcnow()
    live = {"status": "running", "lease_expires_at": (now + timedelta(seconds=100)).isoformat()}
    expired = {"status": "running", "lease_expires_at": (now - timedelta(hours=1)).isoformat()}

    assert seconds_until_takeover(live, now) == pytest.approx(131, abs=1)  # + grace + 1
    assert seconds_until_takeover(expired, now) == 1.0
    assert (
        seconds_until_takeover(
            {"status": "queued", "lease_expires_at": live["lease_expires_at"]}, now
        )
        is None
    )
    assert seconds_until_takeover({"status": "running", "lease_expires_at": None}, now) is None


# --- fenced writes ------------------------------------------------------------------


def test_only_the_lease_owner_can_finish_a_job(db):
    job_id = make_job(db)
    claim_job(db, job_id, "w1", 1, utcnow())

    assert mark_succeeded(db, job_id, 3, 3, owner="intruder") is False
    assert mark_failed(db, job_id, "x", owner="intruder") is False
    assert mark_retrying(db, job_id, "x", owner="intruder", delay_seconds=5) is False
    assert job_row(db, job_id)["status"] == "running"

    assert mark_succeeded(db, job_id, 3, 3, owner="w1") is True
    job = job_row(db, job_id)
    assert (
        job["status"] == "succeeded"
        and job["lease_owner"] is None
        and job["lease_expires_at"] is None
    )


def test_mark_retrying_releases_ownership_and_sets_a_pickup_deadline(db):
    job_id = make_job(db)
    claim_job(db, job_id, "w1", 1, utcnow())
    now = utcnow()

    assert mark_retrying(db, job_id, "rate_limited", owner="w1", delay_seconds=60, now=now)

    job = job_row(db, job_id)
    assert (job["status"], job["error_code"], job["lease_owner"]) == (
        "retrying",
        "rate_limited",
        None,
    )
    assert datetime.fromisoformat(job["lease_expires_at"]) == now + timedelta(seconds=60 + 3600)
    scheduled_at = datetime.fromisoformat(job["scheduled_at"])
    assert claim_job(db, job_id, "w2", 2, scheduled_at - timedelta(microseconds=1)) is None
    assert claim_job(db, job_id, "w2", 2, scheduled_at) is not None


def test_a_reaped_workers_late_result_cannot_overwrite_the_job(db):
    job_id = make_job(db)
    claim_job(db, job_id, "w1", 1, utcnow())
    # w1 stalls; its lease runs out and recovery declares the job lost.
    job_row(db, job_id)["lease_expires_at"] = iso(-timedelta(minutes=10))
    fail_stale_jobs(db, utcnow())

    assert mark_succeeded(db, job_id, 9, 9, owner="w1") is False
    job = job_row(db, job_id)
    assert (
        job["status"] == "failed"
        and job["error_code"] == "worker_lost"
        and job["posts_synced"] == 0
    )


# --- heartbeat ----------------------------------------------------------------------


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


def claimed_job(db, now):
    job_id = make_job(db)
    job_row(db, job_id)["scheduled_at"] = now.isoformat()
    claim_job(db, job_id, "w1", 1, now)
    return job_id


def test_beat_extends_the_lease_and_records_the_heartbeat(db):
    start = utcnow()
    job_id = claimed_job(db, start)
    clock = Clock(start + timedelta(seconds=30))
    hb = LeaseHeartbeat(db, job_id, "w1", acquired_at=start, clock=clock)

    assert hb.beat() is True

    job = job_row(db, job_id)
    assert datetime.fromisoformat(job["lease_expires_at"]) == clock.now + timedelta(seconds=120)
    assert job["heartbeat_at"] == clock.now.isoformat()
    hb.ensure()  # still valid


def test_beat_detects_a_lost_lease_and_ensure_then_raises(db):
    start = utcnow()
    job_id = claimed_job(db, start)
    job_row(db, job_id).update(status="failed", lease_owner=None, lease_expires_at=None)
    hb = LeaseHeartbeat(db, job_id, "w1", acquired_at=start, clock=Clock(start))

    assert hb.beat() is False
    assert hb.lost is True
    with pytest.raises(LeaseLostError):
        hb.ensure()


def test_ensure_raises_once_the_local_lease_has_run_out(db):
    start = utcnow()
    job_id = claimed_job(db, start)
    clock = Clock(start)
    hb = LeaseHeartbeat(db, job_id, "w1", acquired_at=start, clock=clock)

    hb.ensure()
    clock.now = start + timedelta(seconds=121)
    with pytest.raises(LeaseLostError):
        hb.ensure()


def test_a_transient_database_error_does_not_mark_the_lease_lost(db):
    start = utcnow()
    job_id = claimed_job(db, start)
    hb = LeaseHeartbeat(
        db, job_id, "w1", acquired_at=start, clock=Clock(start + timedelta(seconds=30))
    )

    db.update_error = httpx.ConnectError("db down")
    assert hb.beat() is False
    assert hb.lost is False
    hb.ensure()  # the previous lease is still valid locally

    db.update_error = None
    assert hb.beat() is True


def test_heartbeat_stops_renewing_after_the_maximum_run_time(db):
    start = utcnow()
    job_id = claimed_job(db, start)
    before = job_row(db, job_id)["lease_expires_at"]
    clock = Clock(start + timedelta(seconds=7200))
    hb = LeaseHeartbeat(db, job_id, "w1", acquired_at=start, clock=clock)

    assert hb.beat() is False
    assert (
        job_row(db, job_id)["lease_expires_at"] == before
    )  # hung workers cannot hold an account forever


def test_heartbeat_thread_renews_while_running_and_stops_on_exit(db):
    start = utcnow()
    job_id = claimed_job(db, start)
    first = job_row(db, job_id)["heartbeat_at"]
    hb = LeaseHeartbeat(db, job_id, "w1", acquired_at=start, interval_seconds=0.01)

    with hb:
        deadline = time.monotonic() + 5
        while job_row(db, job_id)["heartbeat_at"] == first and time.monotonic() < deadline:
            time.sleep(0.01)

    assert job_row(db, job_id)["heartbeat_at"] != first
    assert hb._thread is not None and not hb._thread.is_alive()


def test_renew_lease_requires_the_owner_and_a_running_job(db):
    job_id = claimed_job(db, utcnow())

    assert renew_lease(db, job_id, "someone-else", utcnow()) is False
    assert renew_lease(db, job_id, "w1", utcnow()) is True
    job_row(db, job_id)["status"] = "failed"
    assert renew_lease(db, job_id, "w1", utcnow()) is False


# --- worker flow ----------------------------------------------------------------------


def test_successful_run_clears_the_lease(db, monkeypatch):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [(POSTS, METRICS)])

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is None

    job = job_row(db, job_id)
    assert job["status"] == "succeeded" and job["posts_synced"] == 1
    assert job["lease_owner"] is None and job["lease_expires_at"] is None
    assert len(db.tables["posts"]) == 1


def test_duplicate_delivery_while_another_worker_is_live_does_not_run_and_defers(db, monkeypatch):
    job_id = make_job(db, status="running", owner="w1", lease_in=timedelta(seconds=100))
    calls = []
    patch_fetch(monkeypatch, [(POSTS, METRICS)], calls)

    delay = worker_module.execute_sync_job(db, job_id, retries=0, max_retries=5)

    assert calls == []
    assert delay is not None and 120 <= delay <= 135  # just after the lease could expire
    job = job_row(db, job_id)
    assert job["status"] == "running" and job["lease_owner"] == "w1"


def test_duplicate_delivery_with_exhausted_transport_retries_waits_for_takeover(db, monkeypatch):
    job_id = make_job(db, status="running", owner="w1", lease_in=timedelta(seconds=90))
    calls = []
    patch_fetch(monkeypatch, [POSTS, METRICS], calls)

    delay = worker_module.execute_sync_job(db, job_id, retries=5, max_retries=5)

    assert calls == []
    assert delay is not None and 120 <= delay <= 135
    job = job_row(db, job_id)
    assert job["status"] == "running" and job["lease_owner"] == "w1"


def test_redelivery_after_a_crash_takes_over_the_expired_lease(db, monkeypatch):
    job_id = make_job(db, status="running", owner="dead", lease_in=-timedelta(minutes=10))
    patch_fetch(monkeypatch, [(POSTS, METRICS)])

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is None

    job = job_row(db, job_id)
    assert job["status"] == "succeeded" and job["attempts"] == 1


def test_worker_abandons_the_attempt_when_it_loses_the_lease(db, monkeypatch):
    job_id = make_job(db)

    def lost(client, job, *, ensure_lease=None):
        raise LeaseLostError(job["id"])

    monkeypatch.setattr(worker_module, "run_youtube_sync", lost)

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is None

    job = job_row(db, job_id)  # untouched: recovery or a newer worker owns it now
    assert job["status"] == "running" and job["error_code"] is None


def test_worker_cannot_overwrite_a_job_recovery_already_failed(db, monkeypatch):
    job_id = make_job(db)

    def run_while_reaped(client, job, *, ensure_lease=None):
        job_row(db, job_id).update(
            status="failed",
            error_code="worker_lost",
            lease_owner=None,
            lease_expires_at=None,
            finished_at=SNAPSHOT,
        )
        return SyncResult(posts=3, metrics=3)

    monkeypatch.setattr(worker_module, "run_youtube_sync", run_while_reaped)

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is None

    job = job_row(db, job_id)
    assert (
        job["status"] == "failed"
        and job["error_code"] == "worker_lost"
        and job["posts_synced"] == 0
    )


def test_sync_writes_nothing_once_the_lease_is_lost(db, monkeypatch):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [(POSTS, METRICS)])

    def lost():
        raise LeaseLostError("job")

    with pytest.raises(LeaseLostError) as exc_info:
        run_youtube_sync(db, job_row(db, job_id), ensure_lease=lost)

    assert not isinstance(exc_info.value, SyncJobError)  # never classified, never recorded
    assert db.tables["posts"] == [] and db.tables["post_metrics"] == []


@pytest.mark.parametrize(
    ("error", "code", "final_status"),
    [
        (YouTubePermanentRefreshError("x"), "token_refresh_rejected", "failed"),
        (YouTubeReauthorizationRequiredError("x"), "reauthorization_required", "failed"),
        (YouTubeTransientRefreshError("x"), "token_refresh_failed", "retrying"),
    ],
)
def test_only_transient_refresh_failures_are_retried(db, monkeypatch, error, code, final_status):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [error])

    delay = worker_module.execute_sync_job(db, job_id, retries=0, max_retries=5)

    job = job_row(db, job_id)
    assert job["status"] == final_status and job["error_code"] == code and job["attempts"] == 1
    assert (delay is not None) == (final_status == "retrying")
    if final_status == "failed":
        assert job["finished_at"] and job["lease_owner"] is None


def test_missing_tokens_fail_immediately_without_retry(db, monkeypatch):
    job_id = make_job(db)
    patch_fetch(monkeypatch, [SyncJobError("reauthorization_required", retryable=False)])

    assert worker_module.execute_sync_job(db, job_id, 0, 5) is None
    job = job_row(db, job_id)
    assert job["status"] == "failed" and job["error_code"] == "reauthorization_required"
