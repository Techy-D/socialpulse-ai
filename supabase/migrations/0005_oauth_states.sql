-- Single-use, hashed OAuth state for the Google/YouTube flow.
-- Backend service-role access only.

create table public.oauth_states (
  state_hash    text primary key,
  user_id       uuid not null references auth.users (id) on delete cascade,
  workspace_id  uuid not null references public.workspaces (id) on delete cascade,
  code_verifier text not null,
  created_at    timestamptz not null default now(),
  expires_at    timestamptz not null,
  used_at       timestamptz,
  constraint oauth_states_expiry_after_creation check (expires_at > created_at)
);

create index oauth_states_expires_at_idx on public.oauth_states (expires_at);

alter table public.oauth_states enable row level security;
-- No policies: anon/authenticated get no access; service_role bypasses RLS.

revoke all on table public.oauth_states from anon, authenticated;
grant all on table public.oauth_states to service_role;
