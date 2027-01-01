"""Opt-in tests of the actual monitoring lease against disposable Redis DB 15."""
import os
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("DAY10_INTEGRATION") != "1", reason="requires disposable Day 10 services"
)

_TARGET = "redis://127.0.0.1:6379/15"


@pytest.fixture
def lease(monkeypatch):
    if os.environ.get("DAY10_TEST_REDIS_URL") != _TARGET:
        pytest.fail("Day 10 requires the exact disposable loopback Redis URL")
    from redis import Redis

    from app.workers import post_monitoring as worker

    monkeypatch.setattr(worker.settings, "celery_broker_url", _TARGET)
    monkeypatch.setattr(worker, "_LEASE_SECONDS", 3)
    client = Redis.from_url(_TARGET, socket_timeout=3, socket_connect_timeout=3)
    if not client.ping():
        pytest.fail("disposable Redis unavailable")
    if client.exists(worker._LOCK_KEY):
        pytest.fail("disposable monitoring lease key already exists")
    yield worker, client
    client.close()


def test_acquisition_excludes_competitor_and_renews(lease):
    worker, client = lease
    with worker._monitoring_lease() as lost:
        assert lost is not None
        with worker._monitoring_lease() as competing:
            assert competing is None
        # The original TTL is three seconds; the heartbeat must keep it alive.
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            assert not lost.is_set()
            assert client.exists(worker._LOCK_KEY)
            time.sleep(0.05)
    assert not client.exists(worker._LOCK_KEY)


def test_expiry_and_old_release_do_not_delete_new_lease(lease):
    worker, client = lease
    first = worker._monitoring_lease()
    acquired = first.__enter__()
    first_open = True
    try:
        assert acquired is not None
        token = client.get(worker._LOCK_KEY)
        assert token is not None
        # Compare and expire atomically so a replacement owner's lease is safe.
        expire_if_owned = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            return redis.call('pexpire', KEYS[1], ARGV[2])
        end
        return 0
        """
        assert client.eval(expire_if_owned, 1, worker._LOCK_KEY, b"other-owner", 1) == 0
        assert client.get(worker._LOCK_KEY) == token
        assert client.eval(expire_if_owned, 1, worker._LOCK_KEY, token, 1) == 1
        deadline = time.monotonic() + 2
        while client.exists(worker._LOCK_KEY) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not client.exists(worker._LOCK_KEY)
        with worker._monitoring_lease() as second:
            assert second is not None
            new_token = client.get(worker._LOCK_KEY)
            first.__exit__(None, None, None)
            first_open = False
            assert new_token is not None
            assert client.get(worker._LOCK_KEY) == new_token
        assert not client.exists(worker._LOCK_KEY)
    finally:
        if first_open:
            first.__exit__(None, None, None)
