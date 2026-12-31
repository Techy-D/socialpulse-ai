-- Disposable representative schema only. The repository does not contain the
-- complete original posts/post_metrics DDL. Production constraints, policies,
-- triggers and column types may differ. Never run this in an existing database.
-- The integration harness requires a fresh, dedicated PostgreSQL instance.
create role anon nologin;
create role authenticated nologin;
create role service_role nologin;

create table public.social_accounts (
  id uuid primary key,
  workspace_id uuid not null,
  platform text not null
);
create table public.posts (
  id uuid primary key,
  social_account_id uuid not null references public.social_accounts(id),
  platform_post_id text not null,
  status text not null,
  published_at timestamptz
);
create table public.post_metrics (
  id uuid primary key default gen_random_uuid(),
  post_id uuid not null references public.posts(id),
  recorded_at timestamptz not null,
  views bigint not null default 0,
  likes bigint not null default 0,
  comments bigint not null default 0,
  shares bigint not null default 0,
  reach bigint not null default 0,
  impressions bigint not null default 0
);
-- Browser roles have no direct write privileges in this representative schema.
alter table public.post_metrics enable row level security;
