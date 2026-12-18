begin;

-- ---------------------------------------------------------------------------
-- image_analysis_cache
-- One validated vision result per (workspace, image content hash, prompt version).
-- The same image is not analysed (and paid for) twice, and the demo keeps working
-- when the model quota is used up. Only the SHA-256 of the image is stored,
-- never the image itself. Results are never shared between workspaces.
-- ---------------------------------------------------------------------------
create table if not exists public.image_analysis_cache (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references public.workspaces(id) on delete cascade,
  image_sha256 text not null,
  prompt_version text not null,
  provider text not null,
  model text not null,
  mime_type text not null,
  width integer not null,
  height integer not null,
  size_bytes integer not null,
  result jsonb not null,
  created_at timestamptz not null default now(),
  last_used_at timestamptz not null default now(),
  constraint image_analysis_cache_sha256_check
    check (image_sha256 ~ '^[0-9a-f]{64}$'),
  constraint image_analysis_cache_dimensions_check
    check (width > 0 and height > 0 and size_bytes > 0),
  constraint image_analysis_cache_workspace_image_prompt_key
    unique (workspace_id, image_sha256, prompt_version)
);

-- ---------------------------------------------------------------------------
-- RLS + privileges (backend-only access via service_role)
-- No policies are created: with RLS enabled and no policies, anon and
-- authenticated are denied; service_role bypasses RLS.
-- ---------------------------------------------------------------------------
alter table public.image_analysis_cache enable row level security;

revoke all on table public.image_analysis_cache from anon, authenticated;

grant select, insert, update, delete on table public.image_analysis_cache to service_role;

commit;
