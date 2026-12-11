-- Day 4: persistent sync job tracking.
-- Workers write with the service role; workspace members may read their jobs.
begin;

create table if not exists public.sync_jobs (
  id                uuid primary key default gen_random_uuid(),
  workspace_id      uuid not null references public.workspaces(id) on delete cascade,
  social_account_id uuid not null,
  platform          text not null check (char_length(platform) > 0),
  status            text not null default 'queued'
    check (status in ('queued', 'running', 'retrying', 'succeeded', 'failed')),
  attempts          int  not null default 0 check (attempts >= 0),
  snapshot_at       timestamptz not null default now(),
  scheduled_at      timestamptz not null default now(),
  started_at        timestamptz,
  finished_at       timestamptz,
  error_code        text,
  posts_synced      int  not null default 0 check (posts_synced >= 0),
  metrics_synced    int  not null default 0 check (metrics_synced >= 0),
  created_at        timestamptz not null default now(),
  -- The account must belong to the same workspace as the job.
  constraint sync_jobs_account_ws_fk
    foreign key (social_account_id, workspace_id)
    references public.social_accounts (id, workspace_id) on delete cascade,
  constraint sync_jobs_finished_chk
    check (status not in ('succeeded', 'failed') or finished_at is not null)
);

create index if not exists sync_jobs_ws_created_idx
  on public.sync_jobs (workspace_id, created_at desc);
create index if not exists sync_jobs_account_created_idx
  on public.sync_jobs (social_account_id, created_at desc);
create index if not exists sync_jobs_active_created_idx
  on public.sync_jobs (created_at)
  where status in ('queued', 'running', 'retrying');

-- At most one active job per account: stops double dispatch at the database level.
create unique index if not exists sync_jobs_one_active_per_account_uidx
  on public.sync_jobs (social_account_id)
  where status in ('queued', 'running', 'retrying');

alter table public.sync_jobs enable row level security;
drop policy if exists sync_jobs_member_select on public.sync_jobs;
create policy sync_jobs_member_select on public.sync_jobs
  for select to authenticated using (public.is_member(workspace_id));

-- Browser roles: read-only through RLS. service_role bypasses RLS for worker writes.
revoke all on public.sync_jobs from anon, authenticated;
grant select on public.sync_jobs to authenticated;
grant all on public.sync_jobs to service_role;

commit;
