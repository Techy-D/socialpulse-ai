-- One brand-safety configuration per workspace.
create table public.workspace_brand_safety_settings (
    workspace_id uuid primary key
        references public.workspaces (id) on delete cascade,
    blocked_keywords text[] not null default '{}'
        check (cardinality(blocked_keywords) <= 1000
               and array_position(blocked_keywords, null) is null),
    blocked_categories text[] not null default '{}'
        check (cardinality(blocked_categories) <= 1000
               and array_position(blocked_categories, null) is null),
    restricted_topics text[] not null default '{}'
        check (cardinality(restricted_topics) <= 1000
               and array_position(restricted_topics, null) is null),
    case_sensitive boolean not null default false,
    match_mode text not null default 'whole_word'
        check (match_mode in ('exact', 'substring', 'whole_word')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

-- Backend (service role) only: RLS is on with no client policies.
alter table public.workspace_brand_safety_settings enable row level security;

revoke all on table public.workspace_brand_safety_settings from anon, authenticated;
grant select, insert, update, delete
    on table public.workspace_brand_safety_settings to service_role;
