"""Persistent sync job tracking and dispatch (service-role, synchronous).

Every function takes the Supabase client so callers control its lifetime and
tests can substitute a fake. Only short error codes are stored; exception
messages never reach the database.

Lease model (why a live worker is never failed)
-----------------------------------------------
``lease_expires_at`` is the deadline by which something must happen to an active
job, otherwise it is considered lost:

* ``queued``   - pickup deadline: ``scheduled_at`` + YOUTUBE_SYNC_QUEUED_TIMEOUT_SECONDS.
* ``running``  - the worker's lease. The worker claims the job with a single
  compare-and-set UPDATE and renews the lease every
  YOUTUBE_SYNC_HEARTBEAT_INTERVAL_SECONDS. A crashed or partitioned worker stops
  renewing, so its lease runs out; a live worker's never does.
* ``retrying`` - backoff delay + pickup deadline, because no worker owns it while
  it waits in the broker.

``fail_stale_jobs`` only touches a job whose lease expired more than
YOUTUBE_SYNC_STALE_GRACE_SECONDS ago (the grace absorbs clock skew between
hosts). Every state change made by a worker is fenced on ``lease_owner``, so a
worker that was declared lost cannot overwrite what recovery or a newer job did.

The partial unique index ``sync_jobs_one_active_per_account_uidx`` is still the
final guard: an account only gets a new job after the previous one left the
active states, and a running job leaves them only by its own worker finishing it
or by its lease having expired.

Rows written before migration 0009 have no lease; for them recovery falls back to
``created_at`` plus YOUTUBE_SYNC_ACTIVE_JOB_TIMEOUT_SECONDS.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Self
from uuid import uuid4

import httpx
from postgrest.exceptions import APIError
from supabase import Client

from app.core.config import settings
from app.services.youtube_oauth import YOUTUBE_PLATFORM

logger = logging.getLogger(__name__)

SYNC_JOBS_TABLE = "sync_jobs"
ACTIVE_STATUSES = ("queued", "running", "retrying")
TERMINAL_STATUSES = ("succeeded", "failed")
_WAITING_STATUSES = ("queued", "retrying")
_UNIQUE_VIOLATION = "23505"


class LeaseLostError(Exception):
    """This worker no longer owns the job (its lease expired or the job was reaped)."""


def utcnow() -> datetime:
    return datetime.now(UTC)


def _seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


def _lease_deadline(now: datetime) -> str:
    return (now + _seconds(settings.youtube_sync_lease_seconds)).isoformat()


def _pickup_deadline(now: datetime, delay_seconds: float = 0.0) -> str:
    return (
        now + _seconds(delay_seconds + settings.youtube_sync_queued_timeout_seconds)
    ).isoformat()


def new_lease_owner() -> str:
    """A random per-attempt token. Deliberately carries no host or process detail."""
    return uuid4().hex


def get_job(client: Client, job_id: str) -> dict[str, Any] | None:
    rows = client.table(SYNC_JOBS_TABLE).select("*").eq("id", job_id).limit(1).execute().data
    return rows[0] if rows else None


def _update_job(
    client: Client,
    job_id: str,
    fields: dict[str, Any],
    *,
    owner: str | None = None,
    statuses: tuple[str, ...] | None = None,
    lease_not_expired_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Update one job, optionally only if it still has this owner / one of these statuses.

    Returns the updated rows, so an empty list means the condition no longer held.
    """
    query = client.table(SYNC_JOBS_TABLE).update(fields).eq("id", job_id)
    if owner is not None:
        query = query.eq("lease_owner", owner)
    if statuses:
        query = query.in_("status", list(statuses))
    if lease_not_expired_at is not None:
        query = query.gt("lease_expires_at", lease_not_expired_at.isoformat())
    return query.execute().data or []


# --- worker side: claim, renew, finish ---------------------------------------


def claim_job(
    client: Client,
    job_id: str,
    owner: str,
    attempt: int,
    now: datetime,
) -> dict[str, Any] | None:
    """Atomically take ownership of a job and mark it running.

    Succeeds when the job is waiting (queued/retrying), or when it is running but
    its previous owner's lease expired (the worker died). Returns the claimed row,
    or None if the job is finished, missing, or held by a live worker. Because each
    branch is one conditional UPDATE, two workers can never both claim a job.
    """
    fields: dict[str, Any] = {
        "status": "running",
        "attempts": attempt,
        "error_code": None,
        "lease_owner": owner,
        "lease_expires_at": _lease_deadline(now),
        "heartbeat_at": now.isoformat(),
    }
    if attempt == 1:
        fields["started_at"] = now.isoformat()

    # A retry delivery that arrives early (or is duplicated by the broker) must
    # not bypass its persisted backoff deadline.
    rows = (
        client.table(SYNC_JOBS_TABLE)
        .update(fields)
        .eq("id", job_id)
        .in_("status", list(_WAITING_STATUSES))
        .lte("scheduled_at", now.isoformat())
        .execute()
        .data
        or []
    )
    if rows:
        return rows[0]

    takeover_cutoff = (now - _seconds(settings.youtube_sync_stale_grace_seconds)).isoformat()
    rows = (
        client.table(SYNC_JOBS_TABLE)
        .update(fields)
        .eq("id", job_id)
        .eq("status", "running")
        .lt("lease_expires_at", takeover_cutoff)
        .execute()
        .data
        or []
    )
    if rows:
        return rows[0]

    # Pre-0009 rows have no lease.  Keep their existing timeout semantics
    # instead of leaving a crashed legacy running job permanently unclaimable.
    legacy_cutoff = (now - _seconds(settings.youtube_sync_active_job_timeout_seconds)).isoformat()
    rows = (
        client.table(SYNC_JOBS_TABLE)
        .update(fields)
        .eq("id", job_id)
        .eq("status", "running")
        .is_("lease_expires_at", "null")
        .lt("created_at", legacy_cutoff)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None


def seconds_until_takeover(job: dict[str, Any], now: datetime) -> float | None:
    """For a running job: seconds until its lease can be taken over (at least 1).

    None if the job is not running or has no lease.
    """
    if job.get("status") != "running" or not job.get("lease_expires_at"):
        return None
    try:
        expires = datetime.fromisoformat(str(job["lease_expires_at"]))
    except ValueError:
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    wait = (expires - now).total_seconds() + settings.youtube_sync_stale_grace_seconds + 1
    return max(wait, 1.0)


def renew_lease(client: Client, job_id: str, owner: str, now: datetime) -> bool:
    """Extend the lease. False means this owner no longer holds the running job."""
    rows = _update_job(
        client,
        job_id,
        {"lease_expires_at": _lease_deadline(now), "heartbeat_at": now.isoformat()},
        owner=owner,
        statuses=("running",),
        lease_not_expired_at=now,
    )
    return bool(rows)


def mark_retrying(
    client: Client,
    job_id: str,
    error_code: str,
    *,
    owner: str,
    delay_seconds: float,
    now: datetime | None = None,
) -> bool:
    """Release the job for a retry. No worker owns it while it waits for the broker."""
    now = now or utcnow()
    rows = _update_job(
        client,
        job_id,
        {
            "status": "retrying",
            "error_code": error_code,
            "scheduled_at": (now + _seconds(delay_seconds)).isoformat(),
            "lease_owner": None,
            "lease_expires_at": _pickup_deadline(now, delay_seconds),
        },
        owner=owner,
        statuses=("running",),
        lease_not_expired_at=now,
    )
    return bool(rows)


def mark_succeeded(
    client: Client,
    job_id: str,
    posts_synced: int,
    metrics_synced: int,
    *,
    owner: str,
) -> bool:
    now = utcnow()
    rows = _update_job(
        client,
        job_id,
        {
            "status": "succeeded",
            "error_code": None,
            "finished_at": now.isoformat(),
            "posts_synced": posts_synced,
            "metrics_synced": metrics_synced,
            "lease_owner": None,
            "lease_expires_at": None,
        },
        owner=owner,
        statuses=("running",),
        lease_not_expired_at=now,
    )
    return bool(rows)


def mark_failed(client: Client, job_id: str, error_code: str, *, owner: str) -> bool:
    now = utcnow()
    rows = _update_job(
        client,
        job_id,
        {
            "status": "failed",
            "error_code": error_code,
            "finished_at": now.isoformat(),
            "lease_owner": None,
            "lease_expires_at": None,
        },
        owner=owner,
        statuses=("running",),
        lease_not_expired_at=now,
    )
    return bool(rows)


# --- dispatcher side: create, enqueue, recover -------------------------------


def fail_unstarted_job(client: Client, job_id: str, error_code: str) -> bool:
    """Fail a job that no worker has picked up. Never touches a running job.

    The dispatcher uses this when enqueueing raised: the broker may still have
    accepted the message, and a worker may already be running the job.
    """
    rows = _update_job(
        client,
        job_id,
        {
            "status": "failed",
            "error_code": error_code,
            "finished_at": utcnow().isoformat(),
            "lease_owner": None,
            "lease_expires_at": None,
        },
        statuses=("queued",),
    )
    return bool(rows)


def fail_stale_jobs(client: Client, now: datetime) -> int:
    """Fail active jobs that are really lost, using a different rule per state.

    * queued: never picked up before its pickup deadline -> ``queue_timeout``.
    * running / retrying: lease expired (no heartbeat, no pickup) -> ``worker_lost``.
    * legacy rows with no lease at all: ``created_at`` older than the active-job
      timeout -> ``timed_out``.

    A job whose lease is still valid (or within the grace window) is never touched,
    so a live worker cannot be failed and its account cannot get a second job.
    Returns the number of jobs failed.
    """
    lease_cutoff = (now - _seconds(settings.youtube_sync_stale_grace_seconds)).isoformat()
    legacy_cutoff = (now - _seconds(settings.youtube_sync_active_job_timeout_seconds)).isoformat()
    finished = {
        "status": "failed",
        "finished_at": now.isoformat(),
        "lease_owner": None,
        "lease_expires_at": None,
    }

    failed = 0
    for statuses, code in (
        (("queued",), "queue_timeout"),
        (("running", "retrying"), "worker_lost"),
    ):
        rows = (
            client.table(SYNC_JOBS_TABLE)
            .update({**finished, "error_code": code})
            .in_("status", list(statuses))
            .lt("lease_expires_at", lease_cutoff)
            .execute()
            .data
            or []
        )
        failed += len(rows)

    legacy = (
        client.table(SYNC_JOBS_TABLE)
        .update({**finished, "error_code": "timed_out"})
        .in_("status", list(ACTIVE_STATUSES))
        .is_("lease_expires_at", "null")
        .lt("created_at", legacy_cutoff)
        .execute()
        .data
        or []
    )
    failed += len(legacy)

    if failed:
        logger.warning("Failed %d stale sync job(s)", failed)
    return failed


def list_connected_youtube_accounts(client: Client) -> list[dict[str, Any]]:
    """YouTube accounts that completed OAuth and hold a stored refresh token."""
    rows = (
        client.table("social_accounts")
        .select("id,workspace_id")
        .eq("platform", YOUTUBE_PLATFORM)
        .not_.is_("refresh_token_enc", "null")
        .execute()
        .data
        or []
    )
    return [r for r in rows if isinstance(r, dict) and r.get("id") and r.get("workspace_id")]


def _recently_synced_account_ids(client: Client, now: datetime) -> set[str]:
    cutoff = now - timedelta(seconds=settings.youtube_sync_min_interval_seconds)
    rows = (
        client.table(SYNC_JOBS_TABLE)
        .select("social_account_id")
        .eq("status", "succeeded")
        .gte("finished_at", cutoff.isoformat())
        .execute()
        .data
        or []
    )
    return {
        str(r["social_account_id"])
        for r in rows
        if isinstance(r, dict) and r.get("social_account_id")
    }


def create_job(
    client: Client,
    *,
    workspace_id: str,
    social_account_id: str,
    now: datetime,
) -> str | None:
    """Insert a queued job. Returns None if the account already has an active job."""
    try:
        result = (
            client.table(SYNC_JOBS_TABLE)
            .insert(
                {
                    "workspace_id": workspace_id,
                    "social_account_id": social_account_id,
                    "platform": YOUTUBE_PLATFORM,
                    "status": "queued",
                    # Fixed once here and reused by every retry of this job.
                    "snapshot_at": now.isoformat(),
                    "scheduled_at": now.isoformat(),
                    # Pickup deadline: a queued job nobody claims by then is lost.
                    "lease_expires_at": _pickup_deadline(now),
                }
            )
            .execute()
        )
    except APIError as exc:
        if getattr(exc, "code", None) == _UNIQUE_VIOLATION:
            return None
        raise
    rows = result.data
    if not rows or not rows[0].get("id"):
        raise RuntimeError("sync job insert returned no row")
    return str(rows[0]["id"])


def dispatch_sync_jobs(client: Client, enqueue: Callable[[str], object]) -> dict[str, int]:
    """Create and enqueue one sync job per eligible connected YouTube account.

    ``enqueue`` receives the new job id (a Celery ``.delay`` in production).
    An account is skipped if it succeeded within the minimum sync interval or
    already has an active job.
    """
    now = utcnow()
    fail_stale_jobs(client, now)
    accounts = list_connected_youtube_accounts(client)
    recently_synced = _recently_synced_account_ids(client, now)

    queued = skipped = failed = 0
    for account in accounts:
        account_id = str(account["id"])
        if account_id in recently_synced:
            skipped += 1
            continue

        try:
            job_id = create_job(
                client,
                workspace_id=str(account["workspace_id"]),
                social_account_id=account_id,
                now=now,
            )
        except (APIError, httpx.HTTPError, RuntimeError) as exc:
            logger.error("Could not create sync job: %s", type(exc).__name__)
            failed += 1
            continue

        if job_id is None:
            skipped += 1
            continue

        try:
            enqueue(job_id)
        except Exception as exc:  # noqa: BLE001 - broker errors vary; the job is marked failed
            logger.error("Could not enqueue sync job: %s", type(exc).__name__)
            # Only an unstarted job: the broker may have delivered it despite the error.
            fail_unstarted_job(client, job_id, "enqueue_failed")
            failed += 1
            continue
        queued += 1

    return {"accounts": len(accounts), "queued": queued, "skipped": skipped, "failed": failed}


# --- heartbeat ---------------------------------------------------------------


class LeaseHeartbeat:
    """Keeps a claimed job's lease alive from a background thread.

    Use as a context manager around the work. ``ensure()`` raises LeaseLostError
    if the lease was lost or ran out locally; call it before writing results.
    ``beat()`` does one renewal and is what the thread calls; tests call it directly.

    Renewals stop after YOUTUBE_SYNC_ACTIVE_JOB_TIMEOUT_SECONDS, so a worker that
    is alive but hung cannot hold an account forever: its lease then lapses and
    recovery fails the job (and ``ensure()`` stops it from writing).
    """

    def __init__(
        self,
        client: Client,
        job_id: str,
        owner: str,
        *,
        acquired_at: datetime,
        clock: Callable[[], datetime] = utcnow,
        interval_seconds: float | None = None,
        lease_seconds: float | None = None,
        max_run_seconds: float | None = None,
    ) -> None:
        self._client = client
        self._job_id = job_id
        self._owner = owner
        self._clock = clock
        self._interval = float(
            interval_seconds
            if interval_seconds is not None
            else settings.youtube_sync_heartbeat_interval_seconds
        )
        self._lease = _seconds(
            lease_seconds if lease_seconds is not None else settings.youtube_sync_lease_seconds
        )
        self._max_run = _seconds(
            max_run_seconds
            if max_run_seconds is not None
            else settings.youtube_sync_active_job_timeout_seconds
        )
        self._acquired_at = acquired_at
        self._valid_until = acquired_at + self._lease
        self._lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def lost(self) -> bool:
        return self._lost

    def ensure(self) -> None:
        """Raise LeaseLostError unless this worker still validly holds the lease."""
        now = self._clock()
        if self._mark_max_runtime_lost(now) or self._lost or now >= self._valid_until:
            self._lost = True
            raise LeaseLostError(self._job_id)

    def _mark_max_runtime_lost(self, now: datetime) -> bool:
        if now - self._acquired_at < self._max_run:
            return False
        if not self._lost:
            logger.error(
                "Sync job %s exceeded its maximum run time; lease no longer renewed", self._job_id
            )
        self._lost = True
        return True

    def beat(self) -> bool:
        """Renew once. True if renewed; False if not (see ``lost`` for permanent loss)."""
        if self._lost:
            return False
        now = self._clock()
        if self._mark_max_runtime_lost(now):
            return False
        try:
            renewed = renew_lease(self._client, self._job_id, self._owner, now)
        except Exception as exc:  # noqa: BLE001 - the thread must survive transient database errors
            logger.warning(
                "Lease renewal failed for sync job %s: %s", self._job_id, type(exc).__name__
            )
            return False
        if not renewed:
            self._lost = True
            logger.error("Sync job %s lost its lease", self._job_id)
            return False
        self._valid_until = now + self._lease
        return True

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.beat()
            if self._lost or self._mark_max_runtime_lost(self._clock()):
                return

    def __enter__(self) -> Self:
        self._thread = threading.Thread(
            target=self._run, name=f"sync-lease-{self._job_id}", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
