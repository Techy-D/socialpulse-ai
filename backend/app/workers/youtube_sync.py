"""Celery tasks: periodic dispatcher and per-account YouTube sync."""

from __future__ import annotations

import logging
import secrets

from supabase import Client

from app.core.config import settings
from app.db.supabase_client import get_supabase_client
from app.services.sync_jobs import (
    TERMINAL_STATUSES,
    LeaseHeartbeat,
    LeaseLostError,
    claim_job,
    dispatch_sync_jobs,
    get_job,
    mark_failed,
    mark_retrying,
    mark_succeeded,
    new_lease_owner,
    seconds_until_takeover,
    utcnow,
)
from app.services.youtube_sync import SyncJobError, run_youtube_sync
from app.workers.celery_app import DISPATCH_TASK_NAME, SYNC_TASK_NAME, celery_app

logger = logging.getLogger(__name__)

_JITTER = secrets.SystemRandom()


def backoff_delay(retries: int) -> float:
    """Exponential backoff with jitter: uniform in [ceiling / 2, ceiling]."""
    ceiling = min(
        settings.youtube_sync_retry_backoff_max_seconds,
        settings.youtube_sync_retry_backoff_seconds * (2**retries),
    )
    return _JITTER.uniform(ceiling / 2, ceiling)


def _delay_if_held_by_live_worker(client: Client, job_id: str) -> float | None:
    """Decide what to do with a delivery that could not claim its job.

    If another worker holds a live lease (a duplicate delivery, or a redelivery
    after a crash that has not expired yet), come back once that lease could have
    run out: a live worker will have finished the job by then, a dead one's job
    can then be taken over. Otherwise there is nothing to do.
    """
    current = get_job(client, job_id)
    if current is None or current.get("status") in TERMINAL_STATUSES:
        return None
    wait = seconds_until_takeover(current, utcnow())
    if wait is None:
        return None
    logger.info("Sync job %s is held by another worker; checking again in %.0fs", job_id, wait)
    return wait


def execute_sync_job(client: Client, job_id: str, retries: int, max_retries: int) -> float | None:
    """Run one attempt of a sync job and record its state.

    The job is claimed with an atomic compare-and-set that records a lease; a
    heartbeat keeps the lease alive while the sync runs, and every state change is
    fenced on lease ownership, so a worker that lost its lease can never overwrite
    the job's current state.

    Returns the delay in seconds before the next attempt if a retry should be
    scheduled, otherwise None.
    """
    job = get_job(client, job_id)
    if job is None:
        logger.error("Sync job %s not found", job_id)
        return None
    if job.get("status") in TERMINAL_STATUSES:
        # Duplicate delivery of an already finished job.
        logger.info("Sync job %s already finished; skipping", job_id)
        return None

    owner = new_lease_owner()
    claimed_at = utcnow()
    # Celery's delivery count is transport state, not a business attempt.  A
    # duplicate delivery that fails to claim this row must not consume retries.
    try:
        persisted_attempts = int(job.get("attempts") or 0)
    except (TypeError, ValueError):
        persisted_attempts = 0
    claimed = claim_job(client, job_id, owner, persisted_attempts + 1, claimed_at)
    if claimed is None:
        return _delay_if_held_by_live_worker(client, job_id)

    # This is the sole retry budget.  Celery delivery/retry counts are transport
    # bookkeeping and can include duplicate deliveries.
    try:
        business_retries = max(int(claimed.get("attempts") or 1) - 1, 0)
    except (TypeError, ValueError):
        business_retries = 0

    heartbeat = LeaseHeartbeat(client, job_id, owner, acquired_at=claimed_at)
    try:
        with heartbeat:
            result = run_youtube_sync(client, claimed, ensure_lease=heartbeat.ensure)
    except LeaseLostError:
        # Recovery or a newer worker owns the job now; touch nothing.
        logger.error("Sync job %s: lease lost; abandoning this attempt", job_id)
        return None
    except SyncJobError as err:
        if err.retryable and business_retries < max_retries:
            delay = backoff_delay(business_retries)
            heartbeat.ensure()
            if mark_retrying(client, job_id, err.code, owner=owner, delay_seconds=delay):
                return delay
            logger.error("Sync job %s: lease lost before it could be retried", job_id)
            return None
        heartbeat.ensure()
        if mark_failed(client, job_id, err.code, owner=owner):
            logger.error("Sync job %s failed: %s", job_id, err.code)
        else:
            logger.error(
                "Sync job %s: lease lost before failure could be recorded (%s)", job_id, err.code
            )
        return None

    heartbeat.ensure()
    if mark_succeeded(client, job_id, result.posts, result.metrics, owner=owner):
        logger.info("Sync job %s succeeded", job_id)
    else:
        logger.error("Sync job %s: lease lost before success could be recorded", job_id)
    return None


@celery_app.task(name=DISPATCH_TASK_NAME)
def dispatch_youtube_syncs() -> dict[str, int]:
    """Queue one sync task for every eligible connected YouTube account."""
    client = get_supabase_client()
    summary = dispatch_sync_jobs(client, enqueue=lambda job_id: sync_youtube_account.delay(job_id))
    logger.info("YouTube sync dispatch: %s", summary)
    return summary


@celery_app.task(bind=True, name=SYNC_TASK_NAME, max_retries=None)
def sync_youtube_account(self, job_id: str) -> None:
    """Sync one account's posts and metrics for an existing sync job."""
    client = get_supabase_client()
    delay = execute_sync_job(
        client,
        job_id,
        retries=self.request.retries,
        max_retries=settings.youtube_sync_max_retries,
    )
    if delay is not None:
        raise self.retry(countdown=delay)
