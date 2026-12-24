begin;

alter table public.schedules
    add column if not exists lease_token uuid,
    add column if not exists lease_expires_at timestamptz,
    add column if not exists next_attempt_at timestamptz,
    add column if not exists provider_post_id text;

create or replace function public.claim_scheduled_publication(
    p_schedule_id uuid,
    p_lease_token uuid
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_draft public.drafts%rowtype;
    v_schedule public.schedules%rowtype;
begin
    if p_schedule_id is null or p_lease_token is null then
        raise exception 'Schedule ID and lease token are required'
            using errcode = 'P0001';
    end if;

    -- Keep the lifecycle lock order: draft first, then schedule.
    select d.*
    into v_draft
    from public.drafts d
    join public.schedules s
      on s.draft_id = d.id
     and s.workspace_id = d.workspace_id
    where s.id = p_schedule_id
    for update of d;

    if not found then
        return null;
    end if;

    select *
    into v_schedule
    from public.schedules
    where id = p_schedule_id
      and workspace_id = v_draft.workspace_id
    for update;

    if not found
       or v_schedule.draft_id <> v_draft.id
       or v_draft.status <> 'scheduled'
       or v_schedule.scheduled_at is null
       or v_schedule.scheduled_at > now()
       or (
            v_schedule.next_attempt_at is not null
            and v_schedule.next_attempt_at > now()
       )
       -- Any residual lease data is ambiguous, including an expired token
       -- or a token with a NULL expiry. Reconciliation must be explicit.
       or v_schedule.lease_token is not null
       or v_schedule.lease_expires_at is not null
       or coalesce(v_schedule.attempts, 0) >= 21 then
        return null;
    end if;

    if not exists (
        select 1
        from public.approvals a
        where a.workspace_id = v_schedule.workspace_id
          and a.draft_id = v_draft.id
          and a.decision = 'approved'
    ) then
        return null;
    end if;

    update public.schedules
    set lease_token = p_lease_token,
        lease_expires_at = now() + interval '5 minutes',
        attempts = coalesce(attempts, 0) + 1
    where id = p_schedule_id
      and workspace_id = v_schedule.workspace_id;

    perform public.transition_draft_status(
        v_schedule.workspace_id,
        v_draft.id,
        'publishing',
        null,
        null
    );

    return jsonb_build_object(
        'schedule_id', v_schedule.id,
        'workspace_id', v_schedule.workspace_id,
        'draft_id', v_draft.id,
        'platform', v_draft.platform,
        'content', v_draft.content,
        'social_account_id', v_schedule.social_account_id,
        'lease_token', p_lease_token,
        'attempts', coalesce(v_schedule.attempts, 0) + 1
    );
end;
$$;

create or replace function public.finish_scheduled_publication(
    p_schedule_id uuid,
    p_lease_token uuid,
    p_provider_post_id text default null,
    p_published_url text default null,
    p_error_code text default null,
    p_retry_at timestamptz default null
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_draft_id uuid;
    v_workspace_id uuid;
    v_status text;
    v_schedule public.schedules%rowtype;
    v_retry_at timestamptz;
    v_now timestamptz := now();
begin
    if p_schedule_id is null or p_lease_token is null then
        raise exception 'Schedule ID and lease token are required'
            using errcode = 'P0001';
    end if;

    -- Keep the lifecycle lock order: draft first, then schedule.
    select d.id, d.workspace_id, d.status
    into v_draft_id, v_workspace_id, v_status
    from public.drafts d
    join public.schedules s
      on s.draft_id = d.id
     and s.workspace_id = d.workspace_id
    where s.id = p_schedule_id
    for update of d;

    if not found then
        raise exception 'Schedule or draft not found'
            using errcode = 'P0002';
    end if;

    select *
    into v_schedule
    from public.schedules
    where id = p_schedule_id
      and workspace_id = v_workspace_id
    for update;

    if not found
       or v_schedule.draft_id <> v_draft_id
       or v_status <> 'publishing'
       or v_schedule.lease_token is distinct from p_lease_token
       or v_schedule.lease_expires_at is null
       or v_schedule.lease_expires_at <= v_now then
        raise exception 'Publishing lease lost or expired'
            using errcode = '40001';
    end if;

    if p_error_code is null then
        if nullif(btrim(p_provider_post_id), '') is null
           or nullif(btrim(p_published_url), '') is null then
            raise exception 'Provider post ID and published URL are required on success'
                using errcode = 'P0001';
        end if;

        update public.schedules
        set provider_post_id = p_provider_post_id,
            published_url = p_published_url,
            published_at = v_now,
            last_error = null,
            lease_token = null,
            lease_expires_at = null,
            next_attempt_at = null
        where id = p_schedule_id
          and workspace_id = v_workspace_id;

        perform public.transition_draft_status(
            v_workspace_id,
            v_draft_id,
            'published',
            null,
            null
        );

        return jsonb_build_object('status', 'published');
    end if;

    if nullif(btrim(p_error_code), '') is null then
        raise exception 'A non-empty error code is required on failure'
            using errcode = 'P0001';
    end if;

    if p_retry_at is not null and p_retry_at <= v_now then
        raise exception 'Retry time must be in the future'
            using errcode = 'P0001';
    end if;

    -- The configured worker allowance is retries + the initial attempt.
    -- The SQL ceiling is twenty-one total claims, matching the claim RPC.
    v_retry_at := case
        when p_retry_at is not null and coalesce(v_schedule.attempts, 0) < 21
            then p_retry_at
        else null
    end;

    update public.schedules
    set last_error = p_error_code,
        next_attempt_at = v_retry_at,
        lease_expires_at = null,
        lease_token = case
            when v_retry_at is not null then p_lease_token
            else null
        end
    where id = p_schedule_id
      and workspace_id = v_workspace_id;

    perform public.transition_draft_status(
        v_workspace_id,
        v_draft_id,
        'failed',
        null,
        null
    );

    return jsonb_build_object(
        'status', 'failed',
        'retry_at', v_retry_at,
        'retryable', v_retry_at is not null
    );
end;
$$;

create or replace function public.retry_failed_publication(
    p_schedule_id uuid,
    p_lease_token uuid,
    p_max_attempts integer default 6
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_draft public.drafts%rowtype;
    v_schedule public.schedules%rowtype;
    v_effective_max_attempts integer;
begin
    if p_schedule_id is null
       or p_lease_token is null
       or p_max_attempts is null
       or p_max_attempts < 1
       or p_max_attempts > 21 then
        raise exception 'Retry arguments are invalid'
            using errcode = 'P0001';
    end if;

    -- The caller can lower the limit but cannot exceed the same twenty-one claims
    -- permitted by claim_scheduled_publication.
    v_effective_max_attempts := least(p_max_attempts, 21);

    -- Keep the lifecycle lock order: draft first, then schedule.
    select d.*
    into v_draft
    from public.drafts d
    join public.schedules s
      on s.draft_id = d.id
     and s.workspace_id = d.workspace_id
    where s.id = p_schedule_id
    for update of d;

    if not found then
        raise exception 'Schedule or draft not found'
            using errcode = 'P0002';
    end if;

    select *
    into v_schedule
    from public.schedules
    where id = p_schedule_id
      and workspace_id = v_draft.workspace_id
    for update;

    if not found
       or v_schedule.draft_id <> v_draft.id
       or v_schedule.workspace_id <> v_draft.workspace_id
       or v_draft.status <> 'failed'
       or v_schedule.lease_token is distinct from p_lease_token
       or v_schedule.lease_expires_at is not null
       or v_schedule.next_attempt_at is null
       or v_schedule.next_attempt_at > now()
       or coalesce(v_schedule.attempts, 0) >= v_effective_max_attempts then
        raise exception 'Retry is not currently authorized'
            using errcode = '40001';
    end if;

    if not exists (
        select 1
        from public.approvals a
        where a.workspace_id = v_schedule.workspace_id
          and a.draft_id = v_draft.id
          and a.decision = 'approved'
    ) then
        raise exception 'Approved decision is required for retry'
            using errcode = 'P0001';
    end if;

    -- Consuming the retained token makes this retry single-use. The next
    -- claim must provide a fresh token after the scheduled time is due.
    update public.schedules
    set lease_token = null,
        lease_expires_at = null,
        next_attempt_at = null
    where id = p_schedule_id
      and workspace_id = v_schedule.workspace_id
      and lease_token = p_lease_token;

    perform public.transition_draft_status(
        v_schedule.workspace_id,
        v_schedule.draft_id,
        'scheduled',
        null,
        'Scheduled publishing retry'
    );

    return jsonb_build_object(
        'status', 'scheduled',
        'schedule_id', p_schedule_id
    );
end;
$$;

create or replace function public.reschedule_schedule(
    p_workspace_id uuid,
    p_schedule_id uuid,
    p_scheduled_at timestamptz,
    p_actor_id uuid
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_draft record;
    v_schedule public.schedules%rowtype;
    v_role text;
    v_old_time timestamptz;
begin
    if p_scheduled_at is null or p_scheduled_at <= now() then
        raise exception 'New scheduled time must be in the future'
            using errcode = 'P0001';
    end if;

    select role
    into v_role
    from public.workspace_members
    where workspace_id = p_workspace_id
      and user_id = p_actor_id;

    if not found or v_role not in ('owner', 'admin') then
        raise exception 'Insufficient permission to reschedule'
            using errcode = '42501';
    end if;

    -- Keep the lifecycle lock order: draft first, then schedule.
    select d.id, d.status
    into v_draft
    from public.drafts d
    join public.schedules s
      on s.draft_id = d.id
     and s.workspace_id = d.workspace_id
    where s.id = p_schedule_id
      and s.workspace_id = p_workspace_id
    for update of d;

    if not found then
        raise exception 'Schedule not found'
            using errcode = 'P0002';
    end if;

    select *
    into v_schedule
    from public.schedules
    where id = p_schedule_id
      and workspace_id = p_workspace_id
    for update;

    if not found then
        raise exception 'Schedule not found'
            using errcode = 'P0002';
    end if;

    if v_schedule.published_at is not null then
        raise exception 'Published schedules cannot be rescheduled'
            using errcode = 'P0001';
    end if;

    if v_draft.status <> 'scheduled' then
        raise exception 'Only scheduled drafts can be rescheduled'
            using errcode = 'P0001';
    end if;

    -- Any residual token or expiry is ambiguous, including expired and
    -- malformed leases; retain the row for explicit reconciliation.
    if v_schedule.lease_token is not null
       or v_schedule.lease_expires_at is not null then
        raise exception 'Schedule has an unresolved publishing lease'
            using errcode = 'P0001';
    end if;

    v_old_time := v_schedule.scheduled_at;

    update public.schedules
    set scheduled_at = p_scheduled_at
    where id = p_schedule_id
      and workspace_id = p_workspace_id;

    insert into public.audit_logs (
        workspace_id,
        actor_id,
        action,
        entity_type,
        entity_id,
        details
    )
    values (
        p_workspace_id,
        p_actor_id,
        'schedule.rescheduled',
        'schedule',
        p_schedule_id,
        jsonb_build_object(
            'draft_id', v_schedule.draft_id,
            'previous_scheduled_at', v_old_time,
            'new_scheduled_at', p_scheduled_at,
            'approval_preserved', true
        )
    );

    return jsonb_build_object(
        'schedule_id', p_schedule_id,
        'draft_id', v_schedule.draft_id,
        'workspace_id', p_workspace_id,
        'previous_scheduled_at', v_old_time,
        'scheduled_at', p_scheduled_at,
        'draft_status', v_draft.status
    );
end;
$$;

create or replace function public.drop_scheduled_post(
    p_workspace_id uuid,
    p_schedule_id uuid,
    p_actor_id uuid,
    p_comment text default null
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_draft_id uuid;
    v_draft_status text;
    v_schedule public.schedules%rowtype;
    v_transition_result jsonb;
begin
    -- Keep the lifecycle lock order: draft first, then schedule.
    select d.id, d.status
    into v_draft_id, v_draft_status
    from public.drafts d
    join public.schedules s
      on s.draft_id = d.id
     and s.workspace_id = d.workspace_id
    where s.id = p_schedule_id
      and s.workspace_id = p_workspace_id
    for update of d;

    if not found then
        raise exception 'Schedule not found or already published'
            using errcode = 'P0002';
    end if;

    select *
    into v_schedule
    from public.schedules
    where id = p_schedule_id
      and workspace_id = p_workspace_id
    for update;

    if not found then
        raise exception 'Schedule not found or already published'
            using errcode = 'P0002';
    end if;

    if v_schedule.published_at is not null then
        raise exception 'Schedule not found or already published'
            using errcode = 'P0002';
    end if;

    if v_draft_status <> 'scheduled' then
        raise exception 'Only scheduled drafts can be dropped'
            using errcode = 'P0001';
    end if;

    -- Any residual token or expiry is ambiguous, including expired and
    -- malformed leases; retain the row for explicit reconciliation.
    if v_schedule.lease_token is not null
       or v_schedule.lease_expires_at is not null then
        raise exception 'Schedule has an unresolved publishing lease'
            using errcode = 'P0001';
    end if;

    v_transition_result := public.transition_draft_status(
        p_workspace_id,
        v_draft_id,
        'discarded',
        p_actor_id,
        coalesce(p_comment, 'Scheduled post dropped')
    );

    delete from public.schedules
    where workspace_id = p_workspace_id
      and draft_id = v_draft_id;

    return jsonb_build_object(
        'draft_id', v_draft_id,
        'workspace_id', p_workspace_id,
        'status', 'discarded',
        'transition', v_transition_result
    );
end;
$$;

-- Restrict every Day 9 RPC to the trusted backend service role.
revoke all on function public.claim_scheduled_publication(uuid, uuid)
    from public, anon, authenticated;
revoke all on function public.finish_scheduled_publication(uuid, uuid, text, text, text, timestamptz)
    from public, anon, authenticated;
revoke all on function public.retry_failed_publication(uuid, uuid, integer)
    from public, anon, authenticated;
revoke all on function public.reschedule_schedule(uuid, uuid, timestamptz, uuid)
    from public, anon, authenticated;
revoke all on function public.drop_scheduled_post(uuid, uuid, uuid, text)
    from public, anon, authenticated;

grant execute on function public.claim_scheduled_publication(uuid, uuid)
    to service_role;
grant execute on function public.finish_scheduled_publication(uuid, uuid, text, text, text, timestamptz)
    to service_role;
grant execute on function public.retry_failed_publication(uuid, uuid, integer)
    to service_role;
grant execute on function public.reschedule_schedule(uuid, uuid, timestamptz, uuid)
    to service_role;
grant execute on function public.drop_scheduled_post(uuid, uuid, uuid, text)
    to service_role;

commit;
