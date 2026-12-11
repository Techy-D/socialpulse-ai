-- Day 4: external platform post id (YouTube video id) for idempotent syncs.
-- Existing rows keep NULL; a unique index permits multiple NULLs, so they stay valid.
begin;

alter table public.posts
  add column if not exists platform_post_id text;

-- A plain (non-partial) unique index so PostgREST upserts can target it
-- with on_conflict=social_account_id,platform_post_id.
create unique index if not exists posts_account_platform_post_uidx
  on public.posts (social_account_id, platform_post_id);

commit;
