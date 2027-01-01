"""Periodic workspace monitoring task registered with the existing Celery app."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from postgrest.exceptions import APIError
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.db.supabase_client import get_supabase_client
from app.services.post_monitoring import SupabaseMonitoringRepository, monitor_workspace_posts
from app.workers.celery_app import POST_MONITORING_TASK_NAME, _ssl_options, celery_app

logger = logging.getLogger(__name__)
_ACCOUNT_PAGE_SIZE = 500
_TASK_ERRORS = (APIError, httpx.HTTPError, RuntimeError, TimeoutError, OSError)
_LOCK_KEY = "socialpulse:post-monitoring:active"
_LEASE_SECONDS = 120


@contextmanager
def _monitoring_lease() -> Iterator[threading.Event | None]:
    """Use the Redis broker for a renewable lease. Fail closed if unavailable."""
    options = _ssl_options(settings.celery_broker_url) or {}
    client = Redis.from_url(
        settings.celery_broker_url, socket_connect_timeout=5, socket_timeout=5, **options
    )
    lock = client.lock(_LOCK_KEY, timeout=_LEASE_SECONDS, thread_local=False)
    stop = threading.Event()
    lost = threading.Event()

    def renew() -> None:
        while not stop.wait(_LEASE_SECONDS / 3):
            try:
                lock.extend(_LEASE_SECONDS, replace_ttl=True)
            except RedisError:
                lost.set()
                return

    try:
        acquired = lock.acquire(blocking=False)
        if not acquired:
            yield None
            return
        heartbeat = threading.Thread(target=renew, daemon=True)
        heartbeat.start()
        try:
            yield lost
        finally:
            stop.set()
            heartbeat.join()
            try:
                lock.release()
            except RedisError:
                logger.warning("Post monitoring lease could not be released")
    finally:
        client.close()


def _workspace_ids(client: Any) -> list[str]:
    """Page account ownership and return each workspace once in stable order."""
    workspace_ids: set[str] = set()
    cursor: str | None = None
    while True:
        query = client.table("social_accounts").select("id,workspace_id").order("id").limit(_ACCOUNT_PAGE_SIZE)
        if cursor is not None:
            query = query.gt("id", cursor)
        rows = query.execute().data or []
        if not rows:
            break
        for row in rows:
            workspace_id = row.get("workspace_id")
            if isinstance(workspace_id, str) and workspace_id:
                workspace_ids.add(workspace_id)
        next_cursor = rows[-1].get("id")
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            raise RuntimeError("monitoring account cursor did not advance")
        cursor = next_cursor
    return sorted(workspace_ids)


def _has_failed_outcomes(result: dict[str, Any]) -> bool:
    return any(
        int(result.get(key, 0) or 0) > 0
        for key in ("provider_failures", "snapshots_failed", "snapshot_conflicts", "snapshots_skipped")
    )


@celery_app.task(name=POST_MONITORING_TASK_NAME, ignore_result=True)
def monitor_published_posts() -> dict[str, Any]:
    """Monitor each workspace once and return an explicit batch outcome.

    A renewable Redis lease prevents overlapping tasks while Redis is healthy.
    Lease loss during an in-flight workspace cannot cancel its database requests.
    """
    try:
        with _monitoring_lease() as lost:
            if lost is None:
                return {"status": "already_running"}
            return _monitor_workspaces(lost)
    except (RedisError, ValueError, *_TASK_ERRORS) as exc:
        logger.error("Post monitoring task failed (%s)", type(exc).__name__)
        raise RuntimeError("post_monitoring_failed") from None


def _monitor_workspaces(lost: threading.Event) -> dict[str, Any]:
    client = get_supabase_client()
    workspaces = _workspace_ids(client)
    results: list[dict[str, Any]] = []
    for workspace_id in workspaces:
        if lost.is_set():
            raise RuntimeError("monitoring_lease_lost")
        try:
            monitoring_result = asyncio.run(
                monitor_workspace_posts(
                    workspace_id, repository=SupabaseMonitoringRepository(client)
                )
            )
            if not isinstance(monitoring_result, dict):
                results.append({"workspace_id": workspace_id, "status": "failed", "error_code": "invalid_result"})
                continue
            status = "partial_failure" if _has_failed_outcomes(monitoring_result) else "success"
            results.append(
                {"workspace_id": workspace_id, "status": status, "monitoring": monitoring_result}
            )
        except _TASK_ERRORS as exc:
            logger.warning("Workspace post monitoring failed (%s)", type(exc).__name__)
            results.append(
                {"workspace_id": workspace_id, "status": "failed", "error_code": "monitoring_failed"}
            )

    failed = sum(item["status"] == "failed" for item in results)
    partial = sum(item["status"] == "partial_failure" for item in results)
    if lost.is_set():
        raise RuntimeError("monitoring_lease_lost")
    logger.info("Post monitoring finished: %d workspaces, %d failed, %d partial", len(workspaces), failed, partial)
    return {
        "status": "partial_failure" if failed or partial else "success",
        "workspaces_seen": len(workspaces),
        "workspaces_succeeded": len(workspaces) - failed - partial,
        "workspaces_partial_failure": partial,
        "workspaces_failed": failed,
        "results": results,
    }
