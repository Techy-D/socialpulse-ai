from __future__ import annotations

import threading
from contextlib import contextmanager

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.workers import post_monitoring as worker_module
from app.workers.celery_app import (
    POST_MONITORING_BEAT_ENTRY,
    POST_MONITORING_TASK_NAME,
    _build_beat_schedule,
    celery_app,
)

_real_monitoring_lease = worker_module._monitoring_lease


@pytest.fixture(autouse=True)
def _local_lease(monkeypatch):
    @contextmanager
    def lease():
        yield threading.Event()

    monkeypatch.setattr(worker_module, "_monitoring_lease", lease)


class _Result:
    def __init__(self, data):
        self.data = data


class _AccountsQuery:
    def __init__(self, rows):
        self.rows = rows
        self.cursor = None

    def select(self, _fields):
        return self

    def order(self, _field):
        return self

    def limit(self, _limit):
        return self

    def gt(self, _field, value):
        self.cursor = value
        return self

    def execute(self):
        rows = [row for row in self.rows if self.cursor is None or row["id"] > self.cursor]
        return _Result(rows[:1])  # Simulate a server-side page cap below the requested size.


class _Client:
    def __init__(self, account_rows):
        self.account_rows = account_rows

    def table(self, name):
        assert name == "social_accounts"
        return _AccountsQuery(self.account_rows)


def test_monitoring_task_is_registered_once_with_one_beat_entry():
    assert worker_module.monitor_published_posts.name == POST_MONITORING_TASK_NAME
    assert celery_app.tasks[POST_MONITORING_TASK_NAME].name == worker_module.monitor_published_posts.name
    entries = [entry for entry in celery_app.conf.beat_schedule.values() if entry["task"] == POST_MONITORING_TASK_NAME]
    assert len(entries) == 1
    assert list(celery_app.conf.beat_schedule).count(POST_MONITORING_BEAT_ENTRY) == 1
    assert "app.workers.post_monitoring" in celery_app.conf.include


def test_monitoring_interval_default_custom_and_beat_expiry():
    assert Settings().post_monitoring_interval_seconds == 3600
    assert Settings(post_monitoring_interval_seconds=900).post_monitoring_interval_seconds == 900
    assert _build_beat_schedule()[POST_MONITORING_BEAT_ENTRY]["schedule"] == float(settings.post_monitoring_interval_seconds)
    custom = _build_beat_schedule(900)[POST_MONITORING_BEAT_ENTRY]
    assert custom["schedule"] == 900.0
    assert custom["options"]["expires"] == 900.0


@pytest.mark.parametrize("interval", [0, -1, 59, 86401, "invalid"])
def test_monitoring_interval_rejects_invalid_or_unreasonable_values(interval):
    with pytest.raises(ValidationError):
        Settings(post_monitoring_interval_seconds=interval)
    with pytest.raises(ValueError, match="POST_MONITORING_INTERVAL_SECONDS"):
        _build_beat_schedule(interval)


def test_monitoring_task_deduplicates_workspaces_and_preserves_service_results(monkeypatch):
    client = _Client([
        {"id": "a1", "workspace_id": "w1"},
        {"id": "a2", "workspace_id": "w1"},
        {"id": "a3", "workspace_id": "w2"},
    ])
    calls = []

    async def monitor(workspace_id, *, repository):
        calls.append((workspace_id, repository.client))
        return {
            "workspace_id": workspace_id,
            "snapshots_persisted": 1,
            "outcomes": [{"post_id": "p1", "status": "persisted"}],
        }

    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: client)
    monkeypatch.setattr(worker_module, "monitor_workspace_posts", monitor)
    result = worker_module.monitor_published_posts.run()

    assert [workspace for workspace, _ in calls] == ["w1", "w2"]
    assert all(used_client is client for _, used_client in calls)
    assert result["status"] == "success"
    assert result["workspaces_succeeded"] == 2
    assert result["results"][0]["monitoring"]["outcomes"] == [
        {"post_id": "p1", "status": "persisted"}
    ]


def test_monitoring_task_reports_partial_collection_and_persistence_failures(monkeypatch):
    client = _Client([{"id": "a1", "workspace_id": "w1"}, {"id": "a2", "workspace_id": "w2"}])

    async def monitor(workspace_id, *, repository):
        if workspace_id == "w1":
            raise RuntimeError("sensitive database detail")
        return {"provider_failures": 1, "snapshots_failed": 1, "outcomes": [
            {"post_id": "p2", "status": "failed", "reason": "database_error"}
        ]}

    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: client)
    monkeypatch.setattr(worker_module, "monitor_workspace_posts", monitor)
    result = worker_module.monitor_published_posts.run()

    assert result["status"] == "partial_failure"
    assert result["workspaces_failed"] == 1
    assert result["workspaces_partial_failure"] == 1
    assert result["results"][0] == {
        "workspace_id": "w1", "status": "failed", "error_code": "monitoring_failed"
    }
    assert result["results"][1]["monitoring"]["outcomes"][0]["status"] == "failed"
    assert "sensitive database detail" not in str(result)


def test_monitoring_task_does_not_claim_success_if_account_scan_fails(monkeypatch):
    class BrokenClient:
        def table(self, _name):
            raise RuntimeError("private database error")

    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: BrokenClient())
    with pytest.raises(RuntimeError, match="post_monitoring_failed") as exc:
        worker_module.monitor_published_posts.run()
    assert "private database error" not in str(exc.value)


def test_monitoring_task_skips_when_lease_is_held(monkeypatch):
    @contextmanager
    def held():
        yield None

    monkeypatch.setattr(worker_module, "_monitoring_lease", held)
    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: pytest.fail("unexpected access"))
    assert worker_module.monitor_published_posts.run() == {"status": "already_running"}


def test_monitoring_task_fails_on_lease_loss(monkeypatch):
    @contextmanager
    def lost_lease():
        lost = threading.Event()
        lost.set()
        yield lost

    monkeypatch.setattr(worker_module, "_monitoring_lease", lost_lease)
    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: _Client([{"id": "a1", "workspace_id": "w1"}]))
    with pytest.raises(RuntimeError, match="post_monitoring_failed"):
        worker_module.monitor_published_posts.run()


def test_redis_lease_skips_held_lock_and_closes_client(monkeypatch):
    class Lock:
        def acquire(self, *, blocking):
            assert blocking is False
            return False

    class Client:
        closed = False

        def lock(self, key, *, timeout, thread_local):
            assert key == worker_module._LOCK_KEY
            assert timeout == worker_module._LEASE_SECONDS
            assert thread_local is False
            return Lock()

        def close(self):
            self.closed = True

    client = Client()
    monkeypatch.setattr(worker_module.Redis, "from_url", lambda *args, **kwargs: client)
    with _real_monitoring_lease() as lease:
        assert lease is None
    assert client.closed


def test_redis_failure_does_not_start_monitoring(monkeypatch):
    from redis.exceptions import ConnectionError

    def unavailable():
        raise ConnectionError("private connection detail")

    monkeypatch.setattr(worker_module, "_monitoring_lease", unavailable)
    monkeypatch.setattr(worker_module, "get_supabase_client", lambda: pytest.fail("unexpected access"))
    with pytest.raises(RuntimeError, match="post_monitoring_failed") as exc:
        worker_module.monitor_published_posts.run()
    assert "private connection detail" not in str(exc.value)
