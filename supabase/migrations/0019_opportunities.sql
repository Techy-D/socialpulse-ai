-- Persistent trend-to-product opportunities.
-- Decisions live here, not in trend_product_matches, so they survive
-- replace_trend_product_matches() deleting or re-upserting match rows.
-- Deliberately no FK to trend_product_matches for the same reason.

-- Needed for the composite FK that keeps links inside the draft's workspace.
-- (products and trends already expose unique keys on (id, workspace_id).)
create unique index if not exists drafts_workspace_id_id_key
    on public.drafts (workspace_id, id);

create table if not exists public.opportunities (
    id uuid primary key default gen_random_uuid(),
    workspace_id uuid not null,
    product_id uuid not null,
    trend_id uuid not null,
    status text not null default 'pending',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),

    constraint opportunities_status_valid
        check (status in ('pending', 'accepted', 'rejected')),
    constraint opportunities_unique_combination
        unique (workspace_id, product_id, trend_id),
    -- Target of the composite FK from opportunity_drafts.
    constraint opportunities_workspace_id_id_key
        unique (workspace_id, id),
    constraint opportunities_product_fk
        foreign key (product_id, workspace_id)
        references public.products (id, workspace_id)
        on delete cascade,
    constraint opportunities_trend_fk
        foreign key (trend_id, workspace_id)
        references public.trends (id, workspace_id)
        on delete cascade
);

-- The unique constraint already serves (workspace_id, product_id, ...) lookups.
create index if not exists opportunities_workspace_status_idx
    on public.opportunities (workspace_id, status, created_at desc);

create index if not exists opportunities_workspace_trend_idx
    on public.opportunities (workspace_id, trend_id);

-- One opportunity can have many drafts (one per platform, etc.).
create table if not exists public.opportunity_drafts (
    opportunity_id uuid not null,
    draft_id uuid not null,
    workspace_id uuid not null,
    created_at timestamptz not null default now(),

    -- Primary key prevents duplicate opportunity-draft links.
    constraint opportunity_drafts_pkey
        primary key (opportunity_id, draft_id),
    constraint opportunity_drafts_opportunity_fk
        foreign key (workspace_id, opportunity_id)
        references public.opportunities (workspace_id, id)
        on delete cascade,
    constraint opportunity_drafts_draft_fk
        foreign key (workspace_id, draft_id)
        references public.drafts (workspace_id, id)
        on delete cascade
);

-- Reverse lookup (draft -> opportunities) and FK cascade support.
create index if not exists opportunity_drafts_workspace_draft_idx
    on public.opportunity_drafts (workspace_id, draft_id);

-- Members can read their workspace's rows; writes use the service role only.
alter table public.opportunities enable row level security;
alter table public.opportunity_drafts enable row level security;

revoke all on table public.opportunities from anon, authenticated;
revoke all on table public.opportunity_drafts from anon, authenticated;
grant select on table public.opportunities to authenticated;
grant select on table public.opportunity_drafts to authenticated;
grant select, insert, update, delete
    on table public.opportunities to service_role;
grant select, insert, update, delete
    on table public.opportunity_drafts to service_role;

drop policy if exists opportunities_member_select on public.opportunities;
create policy opportunities_member_select
    on public.opportunities
    for select
    to authenticated
    using (
        exists (
            select 1
            from public.workspace_members wm
            where wm.workspace_id = opportunities.workspace_id
              and wm.user_id = auth.uid()
        )
    );

drop policy if exists opportunity_drafts_member_select on public.opportunity_drafts;
create policy opportunity_drafts_member_select
    on public.opportunity_drafts
    for select
    to authenticated
    using (
        exists (
            select 1
            from public.workspace_members wm
            where wm.workspace_id = opportunity_drafts.workspace_id
              and wm.user_id = auth.uid()
        )
    );

notify pgrst, 'reload schema';
