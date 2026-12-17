-- Draft generation for accepted opportunities.
--
-- A persistent claim (opportunities.draft_generation_status) stops concurrent
-- requests from both calling the LLM; persist_opportunity_drafts then saves
-- drafts and links atomically. Claims older than the stale timeout can be
-- taken over, and failed attempts release their claim.
-- Each claim carries a caller-generated token; persist and release only act
-- for the current token, so a superseded request cannot touch a newer claim.
-- All three functions are executable by service_role only.

alter table public.opportunities
    add column if not exists draft_generation_status text not null default 'idle'
        constraint opportunities_draft_generation_status_valid
        check (draft_generation_status in ('idle', 'generating', 'completed')),
    add column if not exists draft_generation_started_at timestamptz,
    add column if not exists draft_generation_token uuid;

alter table public.opportunities
    drop constraint if exists opportunities_draft_generation_consistent;

-- Claims made before tokens existed cannot be owned; make them retryable.
update public.opportunities
   set draft_generation_status = 'idle',
       draft_generation_started_at = null,
       draft_generation_token = null
 where draft_generation_status = 'generating'
   and draft_generation_token is null;

-- A start time and token exist exactly while a claim is held.
alter table public.opportunities
    add constraint opportunities_draft_generation_consistent
    check (
        (draft_generation_status = 'generating'
            and draft_generation_started_at is not null
            and draft_generation_token is not null)
        or (draft_generation_status in ('idle', 'completed')
            and draft_generation_started_at is null
            and draft_generation_token is null)
    );

-- Opportunities that already have linked drafts are complete.
update public.opportunities as o
   set draft_generation_status = 'completed'
 where o.draft_generation_status = 'idle'
   and exists (
       select 1
       from public.opportunity_drafts as od
       where od.workspace_id = o.workspace_id
         and od.opportunity_id = o.id
   );

-- Claim generation. Returns true when the caller may generate; false when
-- drafts already exist or another live claim holds the opportunity.
-- Errors: P0002 opportunity not found, 55000 opportunity not accepted.
drop function if exists public.claim_opportunity_draft_generation(uuid, uuid, integer);

create or replace function public.claim_opportunity_draft_generation(
    p_workspace_id uuid,
    p_opportunity_id uuid,
    p_claim_token uuid,
    p_stale_after_seconds integer default 600
)
returns boolean
language plpgsql
security invoker
set search_path = ''
as $$
declare
    v_status text;
    v_generation text;
    v_started timestamptz;
begin
    if p_workspace_id is null or p_opportunity_id is null
       or p_claim_token is null
       or p_stale_after_seconds is null or p_stale_after_seconds <= 0 then
        raise exception 'workspace, opportunity, claim token and a positive timeout are required'
            using errcode = '22023';
    end if;

    select o.status, o.draft_generation_status, o.draft_generation_started_at
      into v_status, v_generation, v_started
    from public.opportunities as o
    where o.id = p_opportunity_id
      and o.workspace_id = p_workspace_id
    for update;

    if not found then
        raise exception 'opportunity not found' using errcode = 'P0002';
    end if;

    if v_status <> 'accepted' then
        raise exception 'opportunity is not accepted' using errcode = '55000';
    end if;

    if exists (
        select 1
        from public.opportunity_drafts as od
        where od.workspace_id = p_workspace_id
          and od.opportunity_id = p_opportunity_id
    ) then
        return false;
    end if;

    -- A live claim blocks; a stale one is taken over.
    if v_generation = 'generating'
       and v_started > pg_catalog.now()
                       - pg_catalog.make_interval(secs => p_stale_after_seconds) then
        return false;
    end if;

    update public.opportunities as o
       set draft_generation_status = 'generating',
           draft_generation_started_at = pg_catalog.now(),
           draft_generation_token = p_claim_token
     where o.id = p_opportunity_id
       and o.workspace_id = p_workspace_id;

    return true;
end;
$$;

-- Release a held claim so the opportunity can be retried. Only the current
-- token releases it. Returns true when a claim was released; a missing,
-- finished or superseded claim is not an error.
drop function if exists public.release_opportunity_draft_generation(uuid, uuid);

create or replace function public.release_opportunity_draft_generation(
    p_workspace_id uuid,
    p_opportunity_id uuid,
    p_claim_token uuid
)
returns boolean
language plpgsql
security invoker
set search_path = ''
as $$
declare
    v_released integer;
begin
    if p_workspace_id is null or p_opportunity_id is null or p_claim_token is null then
        raise exception 'workspace, opportunity and claim token are required'
            using errcode = '22023';
    end if;

    update public.opportunities as o
       set draft_generation_status = 'idle',
           draft_generation_started_at = null,
           draft_generation_token = null
     where o.id = p_opportunity_id
       and o.workspace_id = p_workspace_id
       and o.draft_generation_status = 'generating'
       and o.draft_generation_token = p_claim_token;
    get diagnostics v_released = row_count;

    return v_released > 0;
end;
$$;

-- Save generated drafts and their links atomically and mark generation
-- complete. Requires the opportunity's current claim token unless drafts are
-- already linked, in which case the existing drafts are returned unchanged.
-- Returns {"created": boolean, "drafts": [...]} as jsonb.
-- Errors: P0002 not found, 55000 not accepted, 55006 claim token missing,
-- outdated or not held.
drop function if exists public.persist_opportunity_drafts(uuid, uuid, uuid, jsonb);

create or replace function public.persist_opportunity_drafts(
    p_workspace_id uuid,
    p_opportunity_id uuid,
    p_claim_token uuid,
    p_created_by uuid,
    p_drafts jsonb
)
returns jsonb
language plpgsql
security invoker
set search_path = ''
as $$
declare
    v_status text;
    v_generation text;
    v_token uuid;
    v_trend_id uuid;
    v_created boolean := false;
    v_result jsonb;
begin
    if p_workspace_id is null or p_opportunity_id is null
       or p_drafts is null or pg_catalog.jsonb_typeof(p_drafts) <> 'array'
       or pg_catalog.jsonb_array_length(p_drafts) = 0 then
        raise exception 'workspace, opportunity and a non-empty draft array are required'
            using errcode = '22023';
    end if;

    if exists (
        select 1
        from pg_catalog.jsonb_to_recordset(p_drafts) as d(platform text, content text)
        where d.platform is null or pg_catalog.btrim(d.platform) = ''
           or d.content is null or pg_catalog.btrim(d.content) = ''
    ) then
        raise exception 'each draft needs a platform and content'
            using errcode = '22023';
    end if;

    if exists (
        select 1
        from pg_catalog.jsonb_to_recordset(p_drafts) as d(platform text, content text)
        group by d.platform
        having pg_catalog.count(*) > 1
    ) then
        raise exception 'draft platforms must be unique'
            using errcode = '22023';
    end if;

    -- Row lock serialises claim, persist and release for this opportunity.
    select o.status, o.draft_generation_status, o.draft_generation_token, o.trend_id
      into v_status, v_generation, v_token, v_trend_id
    from public.opportunities as o
    where o.id = p_opportunity_id
      and o.workspace_id = p_workspace_id
    for update;

    if not found then
        raise exception 'opportunity not found' using errcode = 'P0002';
    end if;

    if v_status <> 'accepted' then
        raise exception 'opportunity is not accepted' using errcode = '55000';
    end if;

    if not exists (
        select 1
        from public.opportunity_drafts as od
        where od.workspace_id = p_workspace_id
          and od.opportunity_id = p_opportunity_id
    ) then
        -- A held claim always has a token, so a missing or outdated token fails.
        if v_generation <> 'generating' or v_token is distinct from p_claim_token then
            raise exception 'draft generation claim is missing or no longer current'
                using errcode = '55006';
        end if;

        with inserted as (
            insert into public.drafts
                (workspace_id, social_account_id, trend_id, created_by,
                 platform, content, status)
            select p_workspace_id, null, v_trend_id, p_created_by,
                   d.platform, d.content, 'draft'
            from pg_catalog.jsonb_to_recordset(p_drafts) as d(platform text, content text)
            returning id
        )
        insert into public.opportunity_drafts (opportunity_id, draft_id, workspace_id)
        select p_opportunity_id, i.id, p_workspace_id
        from inserted as i;

        update public.opportunities as o
           set draft_generation_status = 'completed',
               draft_generation_started_at = null,
               draft_generation_token = null
         where o.id = p_opportunity_id
           and o.workspace_id = p_workspace_id;

        v_created := true;
    end if;

    select pg_catalog.jsonb_build_object(
        'created', v_created,
        'drafts', coalesce(
            pg_catalog.jsonb_agg(
                pg_catalog.jsonb_build_object(
                    'id', d.id,
                    'workspace_id', d.workspace_id,
                    'trend_id', d.trend_id,
                    'platform', d.platform,
                    'content', d.content,
                    'status', d.status,
                    'created_at', d.created_at,
                    'updated_at', d.updated_at
                )
                order by d.created_at, d.id
            ),
            '[]'::jsonb
        )
    )
    into v_result
    from public.opportunity_drafts as od
    join public.drafts as d
      on d.workspace_id = od.workspace_id
     and d.id = od.draft_id
    where od.workspace_id = p_workspace_id
      and od.opportunity_id = p_opportunity_id;

    return v_result;
end;
$$;

revoke all on function public.claim_opportunity_draft_generation(uuid, uuid, uuid, integer)
    from public, anon, authenticated;
grant execute on function public.claim_opportunity_draft_generation(uuid, uuid, uuid, integer)
    to service_role;

revoke all on function public.release_opportunity_draft_generation(uuid, uuid, uuid)
    from public, anon, authenticated;
grant execute on function public.release_opportunity_draft_generation(uuid, uuid, uuid)
    to service_role;

revoke all on function public.persist_opportunity_drafts(uuid, uuid, uuid, uuid, jsonb)
    from public, anon, authenticated;
grant execute on function public.persist_opportunity_drafts(uuid, uuid, uuid, uuid, jsonb)
    to service_role;

notify pgrst, 'reload schema';
