"""Opt-in integration tests for migration 0029 on a fresh disposable PostgreSQL.

Requires psql on PATH. Uses a representative schema, not a production schema
replica. The fixed target and empty-database check prevent accidental use of a
user database. CI supplies a new service container for each job.
"""
import json
import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("DAY10_INTEGRATION") != "1", reason="requires disposable Day 10 services"
)

_TARGET = "postgresql://day10_test:day10_test@127.0.0.1:5432/socialpulse_day10_test"
_ROOT = Path(__file__).resolve().parents[3]
_SCHEMA = Path(__file__).parent / "sql" / "day10_schema.sql"
_MIGRATION = _ROOT / "supabase" / "migrations" / "0029_post_metric_snapshot_availability.sql"


def _command():
    if os.environ.get("DAY10_TEST_DATABASE_URL") != _TARGET:
        pytest.fail("Day 10 requires the exact disposable loopback database URL")
    return ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
            _TARGET + "?hostaddr=127.0.0.1&connect_timeout=5"]


def _pg_env(application=None):
    # Prevent libpq environment settings from redirecting the fixed target.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
    if application is not None:
        env["PGAPPNAME"] = application
    return env


def _sql(sql, *, check=True):
    return subprocess.run(
        [*_command(), "-c", sql], capture_output=True, text=True, timeout=20, check=check, env=_pg_env()
    )


def _scalar(sql):
    return _sql(sql).stdout.strip()


@pytest.fixture(scope="module", autouse=True)
def migrated():
    # The database must be empty. Do not drop or reset anything.
    if _scalar("select current_database()") != "socialpulse_day10_test":
        pytest.fail("unexpected database")
    if _scalar("select to_regclass('public.posts') is null and "
               "to_regclass('public.social_accounts') is null and "
               "to_regclass('public.post_metrics') is null") != "t":
        pytest.fail("disposable database must be fresh")
    for path in (_SCHEMA, _MIGRATION):
        subprocess.run(
            [*_command(), "-f", str(path)], capture_output=True, text=True, timeout=30, check=True, env=_pg_env()
        )


def _seed():
    workspace, other, account, post = (str(uuid4()) for _ in range(4))
    _sql(f"insert into public.social_accounts values ('{account}', '{workspace}', 'youtube');"
         f"insert into public.posts(id, social_account_id, platform_post_id, status, published_at) values ('{post}', '{account}', 'video-{post}', 'published', now() - interval '1 day');")
    return workspace, other, account, post


def _rpc(workspace, account, post, *, views=7, role="service_role", measured_like=False, provider_id=None):
    # Inputs are generated UUIDs, a fixed role and an integer from the tests.
    assert role in {"service_role", "anon", "authenticated"}
    from app.analytics.metric_snapshot import build_metric_snapshot

    values = {"views": views, **({"likes": 0} if measured_like else {})}
    snapshot = json.dumps(build_metric_snapshot(values))
    return (f"set role {role}; select public.persist_post_metric_snapshot("
            f"'{workspace}', '{post}', '{account}', '{provider_id or ('video-' + post)}', '2025-01-01T00:00:00Z', "
            f"{views}, 0, 0, 0, 0, 0, '{snapshot}'::jsonb);")


def _result(sql):
    return json.loads(_scalar(sql))


def test_migration_objects_and_rpc_privileges():
    signature = ("public.persist_post_metric_snapshot(uuid,uuid,uuid,text,timestamptz,"
                 "bigint,bigint,bigint,bigint,bigint,bigint,jsonb)")
    assert _scalar("select to_regclass('public.post_metrics_post_id_recorded_at_uidx') is not null") == "t"
    for role, expected in (("anon", "f"), ("authenticated", "f"), ("service_role", "t")):
        assert _scalar(f"select has_function_privilege('{role}', '{signature}', 'EXECUTE')") == expected
    workspace, _, account, post = _seed()
    for role in ("anon", "authenticated"):
        denied = _sql(_rpc(workspace, account, post, role=role), check=False)
        assert denied.returncode != 0
        assert "permission denied" in denied.stderr.lower()


def test_replay_conflict_and_immutable_identifiers():
    workspace, _, account, post = _seed()
    assert _result(_rpc(workspace, account, post)) == {"status": "persisted", "reason": "verified_write"}
    before = _scalar(f"select row_to_json(m)::text from public.post_metrics m where post_id='{post}'")
    assert _result(_rpc(workspace, account, post))["reason"] == "identical_replay"
    assert _result(_rpc(workspace, account, post, views=8))["status"] == "conflict"
    assert _result(_rpc(workspace, account, post, measured_like=True))["status"] == "conflict"
    for assignment in ("views=8", f"id='{uuid4()}'", f"post_id='{uuid4()}'", "recorded_at=now()"):
        result = _sql(f"update public.post_metrics set {assignment} where post_id='{post}'", check=False)
        assert result.returncode != 0
        assert "immutable" in result.stderr.lower()
    duplicate = _sql(f"insert into public.post_metrics(post_id, recorded_at) "
                     f"values ('{post}', '2025-01-01T00:00:00Z')", check=False)
    assert duplicate.returncode != 0
    after = _scalar(f"select row_to_json(m)::text from public.post_metrics m where post_id='{post}'")
    assert after == before


def test_wrong_workspace_is_skipped():
    _, other, account, post = _seed()
    assert _result(_rpc(other, account, post)) == {
        "status": "skipped", "reason": "workspace_ownership_changed"
    }
    assert _scalar(f"select count(*) from public.post_metrics where post_id='{post}'") == "0"


def _wait_for_activity(application, condition):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if _scalar("select exists(select 1 from pg_stat_activity "
                   f"where application_name='{application}' and {condition})") == "t":
            return
        time.sleep(0.05)
    pytest.fail("database session did not reach the expected state")


def test_reassignment_committed_before_rpc_is_rechecked():
    workspace, other, account, post = _seed()
    # Hold the update until the RPC is demonstrably waiting on the account.
    owner_app = "day10_owner_" + uuid4().hex
    owner = subprocess.Popen(_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=_pg_env(owner_app))
    rpc = None
    try:
        owner.stdin.write(f"begin; update public.social_accounts set workspace_id='{other}' "
                          f"where id='{account}';\n")
        owner.stdin.flush()
        _wait_for_activity(owner_app, "state='idle in transaction' and "
                           "query like '%update public.social_accounts%'")
        app = "day10_wait_" + uuid4().hex
        rpc = subprocess.Popen([*_command(), "-c", _rpc(workspace, account, post)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               env=_pg_env(app))
        _wait_for_activity(app, "wait_event_type='Lock'")
        owner.stdin.write("commit;\n\\q\n")
        owner.stdin.flush()
        owner.communicate(timeout=10)
        assert owner.returncode == 0
        output, error = rpc.communicate(timeout=10)
        assert rpc.returncode == 0, error
        assert json.loads(output.strip())["status"] == "skipped"
        assert _scalar(f"select count(*) from public.post_metrics where post_id='{post}'") == "0"
    finally:
        for process in (owner, rpc):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()

def test_provider_id_reassignment_rejects_old_metrics_and_replay():
    workspace, _, account, post = _seed()
    assert _result(_rpc(workspace, account, post))["status"] == "persisted"
    before = _scalar(f"select row_to_json(m)::text from public.post_metrics m where post_id='{post}'")
    _sql(f"update public.posts set platform_post_id='replacement' where id='{post}'")
    assert _result(_rpc(workspace, account, post)) == {
        "status": "skipped", "reason": "provider_post_id_changed"
    }
    assert _scalar(f"select row_to_json(m)::text from public.post_metrics m where post_id='{post}'") == before
    assert _result(_rpc(workspace, account, post, provider_id="replacement"))["reason"] == "identical_replay"
