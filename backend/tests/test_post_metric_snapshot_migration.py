from pathlib import Path

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "0027_post_metric_snapshot_availability.sql"
)


def test_migration_checks_duplicate_snapshots_before_unique_index_and_keeps_history():
    sql = MIGRATION.read_text(encoding="utf-8").lower()

    assert "group by post_id, recorded_at" in sql
    assert "having count(*) > 1" in sql
    assert "raise exception" in sql
    assert sql.index("raise exception") < sql.index("create unique index")
    assert "on public.post_metrics (post_id, recorded_at)" in sql
    assert "delete from" not in sql
    assert "update public.post_metrics" not in sql


def test_migration_adds_nullable_metadata_without_changing_rls():
    sql = MIGRATION.read_text(encoding="utf-8").lower()

    assert "add column if not exists metric_snapshot jsonb" in sql
    assert "enable row level security" not in sql
    assert "create policy" not in sql
    assert "drop policy" not in sql


def test_migration_rejects_mutation_of_existing_snapshot_identity():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    assert "create or replace function public.enforce_immutable_post_metric_snapshot()" in sql
    assert "before update on public.post_metrics" in sql
    assert "is distinct from" in sql
    assert "post metric snapshot identity is immutable" in sql
    assert "return old" in sql
    assert "row(old.id, old.post_id, old.recorded_at" in sql
    assert "row(new.id, new.post_id, new.recorded_at" in sql
    assert "revoke all on function public.enforce_immutable_post_metric_snapshot()" in sql
    assert "from public, anon, authenticated" in sql


def test_snapshot_rpc_source_fences_ownership_and_replays_in_one_transaction():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    rpc = sql.split("create or replace function public.persist_post_metric_snapshot(", 1)[1]
    body = rpc.split("revoke all", 1)[0]
    post_lock = body.index("from public.posts p")
    account_lock = body.index("from public.social_accounts a")
    insert = body.index("insert into public.post_metrics")
    assert post_lock < account_lock < insert
    assert "for share" in body[post_lock:account_lock]
    assert "for share" in body[account_lock:insert]
    assert "v_workspace_id is distinct from p_workspace_id" in body
    assert "v_account_id is distinct from p_social_account_id" in body
    assert "v_platform_post_id is distinct from p_platform_post_id" in body
    assert body.index("v_platform_post_id is distinct") < insert
    assert "on conflict (post_id, recorded_at) do nothing" in body
    assert "is not distinct from" in body
    assert "snapshot_identity_conflict" in body
    assert "security definer" in body
    assert "set search_path = pg_catalog, pg_temp" in body


def test_snapshot_rpc_source_restricts_execution_to_service_role():
    sql = " ".join(MIGRATION.read_text(encoding="utf-8").lower().split())
    signature = (
        "public.persist_post_metric_snapshot( "
        "uuid, uuid, uuid, text, timestamptz, bigint, bigint, bigint, bigint, bigint, bigint, jsonb )"
    )
    assert f"revoke all on function {signature} from public, anon, authenticated;" in sql
    assert f"grant execute on function {signature} to service_role;" in sql
