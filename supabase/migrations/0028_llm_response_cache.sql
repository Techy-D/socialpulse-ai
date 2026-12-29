-- 0027_llm_response_cache.sql
-- Backend-only, workspace-scoped cache for successful LLM responses.

begin;

create table public.llm_response_cache (
    id uuid primary key default gen_random_uuid(),
    workspace_id uuid not null
        references public.workspaces (id) on delete cascade,
    cache_key text not null,  -- SHA-256 of the request; prompts are not stored
    task text not null,
    prompt_version text not null,
    provider text not null,
    model text not null,
    content text not null,    -- the only column holding generated text
    prompt_tokens integer not null,
    completion_tokens integer not null,
    total_tokens integer not null,
    created_at timestamptz not null default now(),
    expires_at timestamptz not null,

    constraint llm_response_cache_workspace_key_unique
        unique (workspace_id, cache_key),  -- upsert conflict target
    constraint llm_response_cache_key_format
        check (cache_key ~ '^[0-9a-f]{64}$'),
    constraint llm_response_cache_prompt_tokens_nonnegative
        check (prompt_tokens >= 0),
    constraint llm_response_cache_completion_tokens_nonnegative
        check (completion_tokens >= 0),
    constraint llm_response_cache_total_tokens_nonnegative
        check (total_tokens >= 0),
    constraint llm_response_cache_expiry_after_creation
        check (expires_at > created_at)
);

-- Supports scheduled deletion of expired entries.
create index llm_response_cache_expires_at_idx
    on public.llm_response_cache (expires_at);

-- RLS with no policies: browser roles get no access.
alter table public.llm_response_cache enable row level security;

revoke all on table public.llm_response_cache from anon, authenticated;

grant select, insert, update, delete
    on table public.llm_response_cache to service_role;

commit;
