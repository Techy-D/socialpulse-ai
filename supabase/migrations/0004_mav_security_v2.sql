-- =====================================================================
-- 0004_mav_security_v2.sql | SocialPulse AI | Day 2 | Owner: MAV
-- Matches the REAL Day 1 schema:
--   social_accounts(id, workspace_id, platform, account_name,
--                   platform_account_id, created_at)
--   posts(id, social_account_id, content, post_type, status, ...)      -- no workspace_id
--   post_metrics(id, post_id, views, likes, comments, ... recorded_at)  -- no workspace_id
--
-- Run ONE "PART" at a time in Supabase SQL Editor. All parts are re-runnable.
-- Order: PART 0, 1, 2, 3. Then PART 4 only when drafts exists.
-- =====================================================================


-- =====================================================================
-- PART 0: token columns on social_accounts (your task 7)
-- =====================================================================
begin;
alter table public.social_accounts
  add column if not exists access_token_enc  text,
  add column if not exists refresh_token_enc text,
  add column if not exists token_expires_at  timestamptz;

-- composite key so schedules can prove the account is in the same workspace
create unique index if not exists social_accounts_id_workspace_uidx
  on public.social_accounts (id, workspace_id);
commit;


-- =====================================================================
-- PART 1: notifications and audit_logs
-- =====================================================================
begin;

create table if not exists public.notifications (
  id           uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references public.workspaces(id) on delete cascade,
  user_id      uuid not null references public.users(id) on delete cascade,
  type         text not null,
  title        text not null,
  body         text,
  actions      jsonb not null default '[]'::jsonb,
  entity_type  text,
  entity_id    uuid,
  read_at      timestamptz,
  created_at   timestamptz not null default now()
);
create index if not exists notifications_user_idx on public.notifications (user_id, read_at);
create index if not exists notifications_ws_idx   on public.notifications (workspace_id);

-- actor_id has no foreign key on purpose: the log must outlive the user
create table if not exists public.audit_logs (
  id           uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references public.workspaces(id) on delete cascade,
  actor_id     uuid,
  action       text not null,
  entity_type  text,
  entity_id    uuid,
  details      jsonb not null default '{}'::jsonb,
  created_at   timestamptz not null default now()
);
create index if not exists audit_ws_idx on public.audit_logs (workspace_id, created_at desc);

commit;


-- =====================================================================
-- PART 2: row level security (browser = SELECT only)
-- Re-run this part whenever SSB adds a table.
-- =====================================================================
begin;

-- helper 1: is the logged-in user a member of this workspace?
create or replace function public.is_member(ws uuid)
returns boolean language sql stable security definer set search_path = public as $$
  select exists (select 1 from public.workspace_members
                 where workspace_id = ws and user_id = auth.uid());
$$;

-- helper 2: does this social account belong to one of my workspaces?
create or replace function public.is_member_of_account(acct uuid)
returns boolean language sql stable security definer set search_path = public as $$
  select exists (
    select 1 from public.social_accounts sa
    join public.workspace_members m on m.workspace_id = sa.workspace_id
    where sa.id = acct and m.user_id = auth.uid());
$$;

-- helper 3: does this post belong to one of my workspaces? (via its account)
create or replace function public.is_member_of_post(pid uuid)
returns boolean language sql stable security definer set search_path = public as $$
  select exists (
    select 1 from public.posts po
    join public.social_accounts sa on sa.id = po.social_account_id
    join public.workspace_members m on m.workspace_id = sa.workspace_id
    where po.id = pid and m.user_id = auth.uid());
$$;

-- tables that HAVE a workspace_id column
do $$
declare t text;
begin
  foreach t in array array[
    'social_accounts','feedback','sentiment_results','products','trends',
    'trend_product_matches','drafts','schedules','approvals',
    'recommendations','llm_usage_logs'
  ] loop
    if to_regclass('public.'||t) is null then
      raise notice 'SKIPPED % (table does not exist)', t; continue;
    end if;
    if not exists (select 1 from information_schema.columns
        where table_schema='public' and table_name=t and column_name='workspace_id') then
      raise notice 'SKIPPED % (no workspace_id column, needs its own policy)', t; continue;
    end if;
    execute format('alter table public.%I enable row level security', t);
    execute format('drop policy if exists %I on public.%I', t||'_member_select', t);
    execute format('create policy %I on public.%I for select to authenticated
                    using (public.is_member(workspace_id))', t||'_member_select', t);
  end loop;
end $$;

-- posts and post_metrics have NO workspace_id: protect them through the account
alter table public.posts enable row level security;
drop policy if exists posts_member_select on public.posts;
create policy posts_member_select on public.posts
  for select to authenticated using (public.is_member_of_account(social_account_id));

alter table public.post_metrics enable row level security;
drop policy if exists post_metrics_member_select on public.post_metrics;
create policy post_metrics_member_select on public.post_metrics
  for select to authenticated using (public.is_member_of_post(post_id));

-- special tables
alter table public.users enable row level security;
drop policy if exists users_self_select on public.users;
create policy users_self_select on public.users
  for select to authenticated using (id = auth.uid());

alter table public.workspaces enable row level security;
drop policy if exists ws_member_select on public.workspaces;
create policy ws_member_select on public.workspaces
  for select to authenticated using (public.is_member(id));

alter table public.workspace_members enable row level security;
drop policy if exists wm_select on public.workspace_members;
create policy wm_select on public.workspace_members
  for select to authenticated
  using (user_id = auth.uid() or public.is_member(workspace_id));

alter table public.notifications enable row level security;
drop policy if exists notif_own_select on public.notifications;
create policy notif_own_select on public.notifications
  for select to authenticated using (user_id = auth.uid());

alter table public.audit_logs enable row level security;
drop policy if exists audit_member_select on public.audit_logs;
create policy audit_member_select on public.audit_logs
  for select to authenticated using (public.is_member(workspace_id));

commit;


-- =====================================================================
-- PART 3: lockdown (browser read-only, tokens hidden, anon nothing)
-- Run only after SSB approves. NOTE: if anyone adds a column to
-- social_accounts later, grant it to authenticated here (column grants).
-- =====================================================================
begin;

revoke all on all tables in schema public from anon;
alter default privileges in schema public revoke all on tables from anon;

revoke insert, update, delete, truncate on all tables in schema public from authenticated;
alter default privileges in schema public
  revoke insert, update, delete, truncate on tables from authenticated;

-- tokens hidden from the browser
revoke select on public.social_accounts from authenticated;
grant select (id, workspace_id, platform, account_name, platform_account_id,
              token_expires_at, created_at)
  on public.social_accounts to authenticated;

-- helpers callable only by logged-in users
revoke execute on function public.is_member(uuid)            from public, anon;
revoke execute on function public.is_member_of_account(uuid) from public, anon;
revoke execute on function public.is_member_of_post(uuid)    from public, anon;
grant  execute on function public.is_member(uuid)            to authenticated;
grant  execute on function public.is_member_of_account(uuid) to authenticated;
grant  execute on function public.is_member_of_post(uuid)    to authenticated;

commit;


-- =====================================================================
-- PART 4: schedules and approvals
-- Needs: drafts table with id + workspace_id, and SSB's OK to add the index.
-- After this, RE-RUN PART 2 and PART 3.
-- =====================================================================
begin;

create unique index if not exists drafts_id_workspace_uidx
  on public.drafts (id, workspace_id);

create table if not exists public.schedules (
  id                uuid primary key default gen_random_uuid(),
  workspace_id      uuid not null references public.workspaces(id) on delete cascade,
  draft_id          uuid not null,
  social_account_id uuid,
  scheduled_at      timestamptz not null,
  approval_deadline timestamptz,
  published_at      timestamptz,
  published_url     text,
  attempts          int not null default 0 check (attempts >= 0),
  last_error        text,
  created_at        timestamptz not null default now(),
  constraint schedules_draft_ws_fk
    foreign key (draft_id, workspace_id)
    references public.drafts (id, workspace_id) on delete cascade,
  constraint schedules_account_ws_fk
    foreign key (social_account_id, workspace_id)
    references public.social_accounts (id, workspace_id)
);
create index if not exists schedules_due_idx   on public.schedules (scheduled_at);
create index if not exists schedules_ws_idx    on public.schedules (workspace_id);
create index if not exists schedules_draft_idx on public.schedules (draft_id);

create table if not exists public.approvals (
  id           uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references public.workspaces(id) on delete cascade,
  draft_id     uuid not null,
  requested_by uuid references public.users(id) on delete set null,
  decided_by   uuid references public.users(id) on delete set null,
  decision     text not null default 'pending'
    check (decision in ('pending','approved','rejected','rescheduled','dropped','expired')),
  comment      text,
  deadline_at  timestamptz,
  decided_at   timestamptz,
  created_at   timestamptz not null default now(),
  constraint approvals_draft_ws_fk
    foreign key (draft_id, workspace_id)
    references public.drafts (id, workspace_id) on delete cascade,
  constraint approvals_decided_at_chk
    check (decision = 'pending' or decided_at is not null)
);
create index if not exists approvals_draft_idx   on public.approvals (draft_id);
create index if not exists approvals_pending_idx on public.approvals (workspace_id, decision, deadline_at);

commit;
--------------------------
-- PART 3b: also remove REFERENCES and TRIGGER (Supabase grants them by default)
--------------------------
 begin;

revoke all on public.social_accounts from authenticated, anon;

grant select (id, workspace_id, platform, account_name, platform_account_id,
              token_expires_at, created_at)
  on public.social_accounts to authenticated;

revoke references, trigger on all tables in schema public from authenticated, anon;

alter default privileges in schema public
  revoke references, trigger on tables from authenticated, anon;

commit;


select grantee, table_name, privilege_type
from information_schema.role_table_grants
where table_schema='public' and grantee in ('anon','authenticated')
  and privilege_type in ('INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER');

  select column_name, privilege_type
from information_schema.column_privileges
where table_schema='public' and table_name='social_accounts'
  and grantee in ('authenticated','anon')
  and column_name in ('access_token_enc','refresh_token_enc');
