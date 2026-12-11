
-- Day 4 follow-up: worker leases for sync_jobs.
--
-- A running job is owned by one worker through a renewable lease.
-- Recovery may only reclaim a job after its lease expires.
--
-- queued   : lease_expires_at = pickup deadline
-- running  : lease_owner + lease_expires_at, renewed by heartbeat
-- retrying : lease_owner NULL, lease_expires_at = retry/pickup deadline
-- terminal : lease_owner and lease_expires_at cleared
--
-- Apply before deploying the matching application code.
-- Existing rows retain NULL lease fields; application code must support
-- the documented fallback for legacy rows.
--
-- Security:
-- Authenticated users may read public job-status columns only.
-- Internal lease fields remain inaccessible through direct table reads.
-- Service-role access is preserved.

begin;

-- 1. Add worker lease columns.
alter table public.sync_jobs
  add column if not exists lease_owner text,
  add column if not exists lease_expires_at timestamptz,
  add column if not exists heartbeat_at timestamptz;

-- 2. Require leases for newly written running jobs.
-- NOT VALID allows existing legacy rows to remain until recovered.
do $$
begin
  if not exists (
    select 1
    from pg_constraint
    where conname = 'sync_jobs_running_lease_chk'
      and conrelid = 'public.sync_jobs'::regclass
  ) then
    alter table public.sync_jobs
      add constraint sync_jobs_running_lease_chk
      check (
        status <> 'running'
        or (
          lease_owner is not null
          and lease_expires_at is not null
        )
      )
      not valid;
  end if;
end
$$;

-- 3. Index lease expiry for active-job recovery sweeps.
create index if not exists sync_jobs_lease_expiry_idx
  on public.sync_jobs (lease_expires_at)
  where status in ('queued', 'running', 'retrying');

-- 4. Restrict authenticated users to public status columns.
-- Remove any existing table-level privileges first.
revoke all on table public.sync_jobs from anon, authenticated;

grant select (
  id,
  workspace_id,
  social_account_id,
  platform,
  status,
  attempts,
  scheduled_at,
  started_at,
  finished_at,
  error_code,
  posts_synced,
  metrics_synced
)
on table public.sync_jobs
to authenticated;

-- Preserve backend service-role access.
grant all on table public.sync_jobs to service_role;

commit;
