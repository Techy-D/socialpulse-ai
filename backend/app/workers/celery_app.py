"""Celery application: Redis broker (Upstash-compatible) and the Beat schedule."""

from __future__ import annotations

import ssl

from celery import Celery

from app.core.config import settings
from app.core.log_redaction import install_log_redaction

install_log_redaction()

DISPATCH_TASK_NAME = "app.workers.youtube_sync.dispatch_youtube_syncs"
SYNC_TASK_NAME = "app.workers.youtube_sync.sync_youtube_account"

APPROVAL_EXPIRY_TASK_NAME = "app.workers.approval_expiry.check_overdue_approvals"
POST_MONITORING_TASK_NAME = "app.workers.post_monitoring.monitor_published_posts"
POST_MONITORING_BEAT_ENTRY = "monitor-published-post-metrics"
POST_MONITORING_MIN_INTERVAL_SECONDS = 60
POST_MONITORING_MAX_INTERVAL_SECONDS = 86400

_CERT_REQS = {
    "required": ssl.CERT_REQUIRED,
    "optional": ssl.CERT_OPTIONAL,
    "none": ssl.CERT_NONE,
}


def _ssl_options(broker_url: str) -> dict | None:
    """TLS options for rediss:// URLs (Upstash); None for plain redis://."""
    if not broker_url.lower().startswith("rediss://"):
        return None
    mode = settings.celery_redis_ssl_cert_reqs.strip().lower()
    if mode not in _CERT_REQS:
        raise RuntimeError("CELERY_REDIS_SSL_CERT_REQS must be one of: required, optional, none")
    return {"ssl_cert_reqs": _CERT_REQS[mode]}


celery_app = Celery(
    "socialpulse",
    broker=settings.celery_broker_url,
    include=[
        "app.workers.youtube_sync",
        "app.workers.approval_expiry",
        "app.workers.publishing",
        "app.workers.post_monitoring",
    ],
)

def _build_beat_schedule(post_monitoring_interval_seconds: int | None = None) -> dict[str, dict]:
    """Build the single application Beat schedule with validated monitoring cadence."""
    interval = (
        settings.post_monitoring_interval_seconds
        if post_monitoring_interval_seconds is None
        else post_monitoring_interval_seconds
    )
    if (
        not isinstance(interval, int)
        or isinstance(interval, bool)
        or not POST_MONITORING_MIN_INTERVAL_SECONDS <= interval <= POST_MONITORING_MAX_INTERVAL_SECONDS
    ):
        raise ValueError("POST_MONITORING_INTERVAL_SECONDS must be between 60 and 86400")
    return {
        "dispatch-youtube-syncs": {
            "task": DISPATCH_TASK_NAME,
            "schedule": float(settings.youtube_sync_dispatch_interval_seconds),
        },
        "check-overdue-approvals": {
            "task": APPROVAL_EXPIRY_TASK_NAME,
            "schedule": 300.0,
        },
        POST_MONITORING_BEAT_ENTRY: {
            "task": POST_MONITORING_TASK_NAME,
            "schedule": float(interval),
            # Do not let a delayed periodic delivery accumulate past its cadence.
            "options": {"expires": float(interval)},
        },
    }


celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    task_serializer="json",
    accept_content=["json"],
    # Job state lives in the sync_jobs table, so no result backend is needed.
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    beat_schedule=_build_beat_schedule(),
)

_broker_ssl = _ssl_options(settings.celery_broker_url)
if _broker_ssl is not None:
    celery_app.conf.broker_use_ssl = _broker_ssl
