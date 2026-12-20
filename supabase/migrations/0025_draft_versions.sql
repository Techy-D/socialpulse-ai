begin;

alter table public.drafts
    add column if not exists content_revision integer not null default 1
        check (content_revision >= 1);

create table if not exists public.draft_versions (
    id uuid primary key default gen_random_uuid(),
    workspace_id uuid not null,
    draft_id uuid not null,
    version_number integer not null check (version_number >= 1),
    content text not null,
    actor_id uuid,
    change_type text not null check (change_type in ('save', 'edit', 'regenerate')),
    reason text,
    created_at timestamptz not null default now(),
    constraint draft_versions_number_unique unique (workspace_id, draft_id, version_number),
    constraint draft_versions_draft_fk foreign key (workspace_id, draft_id)
        references public.drafts (workspace_id, id) on delete cascade
);

create index if not exists draft_versions_history_idx
    on public.draft_versions (workspace_id, draft_id, version_number desc);

create or replace function public.reject_draft_version_mutation()
returns trigger language plpgsql set search_path = public, pg_temp
as $$
begin
    raise exception 'Draft versions cannot be updated' using errcode = '55000';
end;
$$;

drop trigger if exists draft_versions_immutable on public.draft_versions;
create trigger draft_versions_immutable
    before update on public.draft_versions
    for each row execute function public.reject_draft_version_mutation();

create or replace function public.create_initial_draft_version()
returns trigger language plpgsql security definer set search_path = public, pg_temp
as $$
begin
    insert into public.draft_versions
        (workspace_id, draft_id, version_number, content, actor_id, change_type, reason, created_at)
    values (new.workspace_id, new.id, new.content_revision, new.content, new.created_by,
        'save', coalesce(nullif(current_setting('socialpulse.draft_version_reason', true), ''), 'Initial draft content'), new.created_at);
    return new;
end;
$$;

drop trigger if exists drafts_create_initial_version on public.drafts;
create trigger drafts_create_initial_version
    after insert on public.drafts
    for each row execute function public.create_initial_draft_version();

-- Existing drafts become version 1 without changing their content.
insert into public.draft_versions
    (workspace_id, draft_id, version_number, content, actor_id, change_type, reason, created_at)
select d.workspace_id, d.id, 1, d.content, d.created_by, 'save', 'Initial existing draft', d.created_at
from public.drafts d
on conflict (workspace_id, draft_id, version_number) do nothing;

alter table public.draft_versions enable row level security;
revoke all on table public.draft_versions from anon, authenticated;
grant select on table public.draft_versions to authenticated;
grant select, insert on table public.draft_versions to service_role;

drop policy if exists draft_versions_member_select on public.draft_versions;
create policy draft_versions_member_select on public.draft_versions
    for select to authenticated
    using (public.is_member(workspace_id));

create or replace function public.create_draft_with_version(
    p_workspace_id uuid, p_created_by uuid, p_platform text, p_content text,
    p_trend_id uuid default null, p_change_reason text default null,
    p_opportunity_id uuid default null
) returns jsonb
language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_draft public.drafts%rowtype;
    v_role text;
    v_opportunity public.opportunities%rowtype;
    v_effective_reason text;
begin
    select role into v_role from public.workspace_members
    where workspace_id = p_workspace_id and user_id = p_created_by;
    if p_workspace_id is null or p_created_by is null or p_content is null or btrim(p_content) = '' or p_platform is null or btrim(p_platform) = '' then
        raise exception 'Draft input is invalid' using errcode = '22023';
    end if;
    if v_role is null or v_role not in ('member', 'owner', 'admin') then
        raise exception 'Draft input or workspace membership is invalid' using errcode = '42501';
    end if;
    if p_trend_id is not null and not exists (
        select 1 from public.trends where id = p_trend_id and workspace_id = p_workspace_id
    ) then
        raise exception 'Trend not found in this workspace' using errcode = 'P0002';
    end if;
    if p_opportunity_id is not null then
        select * into v_opportunity from public.opportunities
        where id = p_opportunity_id and workspace_id = p_workspace_id
        for update;
        if not found or v_opportunity.status <> 'accepted' then
            raise exception 'Accepted opportunity not found in this workspace' using errcode = 'P0002';
        end if;
        if p_trend_id is not null and p_trend_id <> v_opportunity.trend_id then
            raise exception 'Draft trend does not match its opportunity' using errcode = '22023';
        end if;
        p_trend_id := v_opportunity.trend_id;
        if exists (
            select 1 from public.opportunity_drafts od
            join public.drafts linked on linked.id = od.draft_id and linked.workspace_id = od.workspace_id
            where od.workspace_id = p_workspace_id and od.opportunity_id = p_opportunity_id
              and linked.platform = p_platform
        ) then
            raise exception 'Opportunity already has a draft for this platform' using errcode = 'P0001';
        end if;
    end if;
    v_effective_reason := coalesce(nullif(pg_catalog.btrim(p_change_reason), ''), 'Initial draft content');
    perform pg_catalog.set_config('socialpulse.draft_version_reason', v_effective_reason, true);
    insert into public.drafts (workspace_id, created_by, platform, content, trend_id, status, content_revision)
    values (p_workspace_id, p_created_by, p_platform, p_content, p_trend_id, 'draft', 1)
    returning * into v_draft;
    if p_opportunity_id is not null then
        insert into public.opportunity_drafts (opportunity_id, draft_id, workspace_id)
        values (p_opportunity_id, v_draft.id, p_workspace_id);
    end if;
    insert into public.audit_logs (workspace_id, actor_id, action, entity_type, entity_id, details)
    values (p_workspace_id, p_created_by, 'draft.content_version_created', 'draft', v_draft.id,
        jsonb_build_object('version_number', 1, 'change_type', 'save', 'reason', v_effective_reason));
    return jsonb_build_object('id', v_draft.id, 'workspace_id', p_workspace_id,
        'platform', p_platform, 'content', p_content, 'status', v_draft.status,
        'content_revision', 1, 'created_at', v_draft.created_at, 'updated_at', v_draft.updated_at);
end;
$$;

create or replace function public.update_draft_content_version(
    p_workspace_id uuid, p_draft_id uuid, p_actor_id uuid, p_content text,
    p_change_type text, p_reason text default null, p_expected_revision integer default null,
    p_authorize_only boolean default false
) returns jsonb
language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_draft public.drafts%rowtype;
    v_role text;
    v_next integer;
begin
    if p_change_type not in ('edit', 'regenerate') or p_content is null or btrim(p_content) = '' then
        raise exception 'Invalid draft content update' using errcode = '22023';
    end if;
    select role into v_role from public.workspace_members
    where workspace_id = p_workspace_id and user_id = p_actor_id;
    if v_role is null then
        raise exception 'Workspace membership required' using errcode = '42501';
    end if;
    select * into v_draft from public.drafts
    where id = p_draft_id and workspace_id = p_workspace_id for update;
    if not found then raise exception 'Draft not found' using errcode = 'P0002'; end if;
    if v_draft.status not in ('draft', 'rejected') then
        raise exception 'Draft is not editable in its current status' using errcode = 'P0001';
    end if;
    if v_role = 'member' and v_draft.created_by is distinct from p_actor_id then
        raise exception 'Members may only edit their own drafts' using errcode = '42501';
    elsif v_role not in ('member', 'owner', 'admin') then
        raise exception 'Unsupported workspace role' using errcode = '42501';
    end if;
    if p_expected_revision is not null and p_expected_revision <> v_draft.content_revision then
        if p_expected_revision + 1 = v_draft.content_revision and v_draft.content = p_content and exists (
            select 1 from public.draft_versions dv
            where dv.workspace_id = p_workspace_id and dv.draft_id = p_draft_id
              and dv.version_number = v_draft.content_revision
              and dv.actor_id = p_actor_id and dv.change_type = p_change_type
              and dv.content = p_content
        ) then
            return jsonb_build_object('draft_id', p_draft_id, 'workspace_id', p_workspace_id,
                'platform', v_draft.platform, 'trend_id', v_draft.trend_id, 'content', v_draft.content,
                'status', v_draft.status, 'content_revision', v_draft.content_revision,
                'updated_at', v_draft.updated_at, 'replayed', true, 'authorized', true);
        end if;
        raise exception 'Draft revision changed' using errcode = '40001';
    end if;
    if p_authorize_only then
        return jsonb_build_object('draft_id', p_draft_id, 'workspace_id', p_workspace_id,
            'platform', v_draft.platform, 'status', v_draft.status,
            'content_revision', v_draft.content_revision, 'authorized', true);
    end if;
    v_next := v_draft.content_revision + 1;
    if v_draft.status = 'rejected' then
        perform public.transition_draft_status(
            p_workspace_id, p_draft_id, 'draft', p_actor_id,
            coalesce(p_reason, 'Draft content updated')
        );
    end if;
    update public.drafts set content = p_content, content_revision = v_next,
        updated_at = now()
    where id = p_draft_id and workspace_id = p_workspace_id;
    insert into public.draft_versions
        (workspace_id, draft_id, version_number, content, actor_id, change_type, reason)
    values (p_workspace_id, p_draft_id, v_next, p_content, p_actor_id, p_change_type, p_reason);
    insert into public.audit_logs (workspace_id, actor_id, action, entity_type, entity_id, details)
    values (p_workspace_id, p_actor_id, 'draft.content_version_created', 'draft', p_draft_id,
        jsonb_build_object('version_number', v_next, 'change_type', p_change_type, 'reason', p_reason));
    return jsonb_build_object('draft_id', p_draft_id, 'workspace_id', p_workspace_id,
        'platform', v_draft.platform, 'trend_id', v_draft.trend_id, 'content', p_content,
        'status', case when v_draft.status = 'rejected' then 'draft' else v_draft.status end,
        'content_revision', v_next, 'updated_at', now());
end;
$$;

revoke all on function public.create_draft_with_version(uuid, uuid, text, text, uuid, text, uuid) from public, anon, authenticated;
revoke all on function public.update_draft_content_version(uuid, uuid, uuid, text, text, text, integer, boolean) from public, anon, authenticated;
grant execute on function public.create_draft_with_version(uuid, uuid, text, text, uuid, text, uuid) to service_role;
grant execute on function public.update_draft_content_version(uuid, uuid, uuid, text, text, text, integer, boolean) to service_role;

commit;
