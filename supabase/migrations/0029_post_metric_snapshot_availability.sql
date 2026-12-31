-- Day 10: retain per-metric availability and make snapshot upserts idempotent.
begin;

do $$
begin
  if exists (
    select 1
    from public.post_metrics
    group by post_id, recorded_at
    having count(*) > 1
  ) then
    raise exception using
      errcode = '23505',
      message = 'Cannot add post_metrics(post_id, recorded_at) uniqueness: duplicate snapshots exist; reconcile them without deleting history.';
  end if;
end
$$;

alter table public.post_metrics
  add column if not exists metric_snapshot jsonb;

comment on column public.post_metrics.metric_snapshot is
  'Day 10 authoritative metric availability object: status, per-metric values and availability. NULL on historical rows means unknown.';

create unique index if not exists post_metrics_post_id_recorded_at_uidx
  on public.post_metrics (post_id, recorded_at);

-- Prevent legacy upsert writers from mutating an existing snapshot identity.
create or replace function public.enforce_immutable_post_metric_snapshot()
returns trigger
language plpgsql
set search_path = public, pg_temp
as $$
begin
  if row(old.id, old.post_id, old.recorded_at, old.views, old.likes, old.comments,
         old.shares, old.reach, old.impressions, old.metric_snapshot)
     is distinct from
     row(new.id, new.post_id, new.recorded_at, new.views, new.likes, new.comments,
         new.shares, new.reach, new.impressions, new.metric_snapshot) then
    raise exception using
      errcode = '23505',
      message = 'post metric snapshot identity is immutable';
  end if;
  return old;
end
$$;

-- Trigger execution does not require callers to invoke this function directly.
revoke all on function public.enforce_immutable_post_metric_snapshot()
  from public, anon, authenticated;

do $$
begin
  if not exists (
    select 1 from pg_trigger
    where tgname = 'post_metrics_immutable_snapshot'
      and tgrelid = 'public.post_metrics'::regclass
      and not tgisinternal
  ) then
    create trigger post_metrics_immutable_snapshot
      before update on public.post_metrics
      for each row execute function public.enforce_immutable_post_metric_snapshot();
  end if;
end
$$;

-- Only the backend service role may persist verified monitoring snapshots.
-- Lock the post first and its account second. SHARE conflicts with ownership
-- updates and deletes, keeping the relationship stable until this transaction ends.
-- Remove the former signature so PostgREST cannot call an unfenced overload.
drop function if exists public.persist_post_metric_snapshot(
  uuid, uuid, uuid, timestamptz, bigint, bigint, bigint, bigint, bigint, bigint, jsonb
);

create or replace function public.persist_post_metric_snapshot(
  p_workspace_id uuid,
  p_post_id uuid,
  p_social_account_id uuid,
  p_platform_post_id text,
  p_recorded_at timestamptz,
  p_views bigint,
  p_likes bigint,
  p_comments bigint,
  p_shares bigint,
  p_reach bigint,
  p_impressions bigint,
  p_metric_snapshot jsonb
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_account_id uuid;
  v_platform_post_id text;
  v_workspace_id uuid;
  v_platform text;
  v_status text;
  v_published_at timestamptz;
  v_inserted_id uuid;
  v_existing public.post_metrics%rowtype;
begin
  if p_workspace_id is null or p_post_id is null or p_social_account_id is null
     or p_platform_post_id is null or btrim(p_platform_post_id) = ''
     or p_recorded_at is null or not isfinite(p_recorded_at)
     or p_views is null or p_likes is null or p_comments is null
     or p_shares is null or p_reach is null or p_impressions is null
     or least(p_views, p_likes, p_comments, p_shares, p_reach, p_impressions) < 0
     or jsonb_typeof(p_metric_snapshot) is distinct from 'object'
     or coalesce(p_metric_snapshot->>'status', '') not in ('success', 'provider_error')
     or jsonb_typeof(p_metric_snapshot->'values') is distinct from 'object'
     or jsonb_typeof(p_metric_snapshot->'availability') is distinct from 'object' then
    return jsonb_build_object('status', 'failed', 'reason', 'invalid_snapshot');
  end if;

  select p.social_account_id, p.platform_post_id, p.status, p.published_at
    into v_account_id, v_platform_post_id, v_status, v_published_at
    from public.posts p where p.id = p_post_id
    for share;
  if not found or v_account_id is distinct from p_social_account_id then
    return jsonb_build_object('status', 'skipped', 'reason', 'post_account_changed');
  end if;

  if v_platform_post_id is distinct from p_platform_post_id then
    return jsonb_build_object('status', 'skipped', 'reason', 'provider_post_id_changed');
  end if;

  select a.workspace_id, a.platform into v_workspace_id, v_platform
    from public.social_accounts a where a.id = v_account_id
    for share;
  if not found or v_workspace_id is distinct from p_workspace_id then
    return jsonb_build_object('status', 'skipped', 'reason', 'workspace_ownership_changed');
  end if;
  if v_status is distinct from 'published' or v_published_at is null
     or not isfinite(v_published_at) or v_published_at > now()
     or lower(v_platform) is distinct from 'youtube' then
    return jsonb_build_object('status', 'skipped', 'reason', 'post_ineligible');
  end if;

  insert into public.post_metrics
    (post_id, recorded_at, views, likes, comments, shares, reach, impressions, metric_snapshot)
  values
    (p_post_id, p_recorded_at, p_views, p_likes, p_comments, p_shares, p_reach,
     p_impressions, p_metric_snapshot)
  on conflict (post_id, recorded_at) do nothing
  returning id into v_inserted_id;
  if found then
    return jsonb_build_object('status', 'persisted', 'reason', 'verified_write');
  end if;

  select * into v_existing from public.post_metrics
    where post_id = p_post_id and recorded_at = p_recorded_at
    for share;
  if not found then
    return jsonb_build_object('status', 'failed', 'reason', 'persistence_unconfirmed');
  end if;
  if row(v_existing.views, v_existing.likes, v_existing.comments, v_existing.shares,
         v_existing.reach, v_existing.impressions, v_existing.metric_snapshot)
     is not distinct from
     row(p_views, p_likes, p_comments, p_shares, p_reach, p_impressions, p_metric_snapshot) then
    return jsonb_build_object('status', 'persisted', 'reason', 'identical_replay');
  end if;
  return jsonb_build_object('status', 'conflict', 'reason', 'snapshot_identity_conflict');
end
$$;

revoke all on function public.persist_post_metric_snapshot(
  uuid, uuid, uuid, text, timestamptz, bigint, bigint, bigint, bigint, bigint, bigint, jsonb
) from public, anon, authenticated;
grant execute on function public.persist_post_metric_snapshot(
  uuid, uuid, uuid, text, timestamptz, bigint, bigint, bigint, bigint, bigint, bigint, jsonb
) to service_role;

commit;
