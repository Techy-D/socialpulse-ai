-- Product embeddings (pgvector). Dimension is discovered at runtime, so the
-- vector column is unconstrained and the actual dimension is stored per row.

create extension if not exists vector;

-- Needed for the composite FK that keeps embeddings inside the product's workspace.
create unique index if not exists products_workspace_id_id_key
    on public.products (workspace_id, id);

create table if not exists public.product_embeddings (
    id uuid primary key default gen_random_uuid(),
    workspace_id uuid not null,
    product_id uuid not null,
    embedding_model text not null,
    dimension integer not null,
    embedding vector not null,
    content_hash text not null,
    source_text text not null,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),

    constraint product_embeddings_model_not_blank
        check (length(btrim(embedding_model)) > 0),
    constraint product_embeddings_dimension_positive
        check (dimension > 0),
    constraint product_embeddings_dimension_matches_vector
        check (vector_dims(embedding) = dimension),
    constraint product_embeddings_unique_per_model
        unique (workspace_id, product_id, embedding_model),
    constraint product_embeddings_product_fk
        foreign key (workspace_id, product_id)
        references public.products (workspace_id, id)
        on delete cascade
);

create index if not exists product_embeddings_workspace_model_idx
    on public.product_embeddings (workspace_id, embedding_model);

-- Members can read their workspace's rows; writes use the service role only.
alter table public.product_embeddings enable row level security;

drop policy if exists product_embeddings_member_select on public.product_embeddings;
create policy product_embeddings_member_select
    on public.product_embeddings
    for select
    using (
        exists (
            select 1
            from public.workspace_members wm
            where wm.workspace_id = product_embeddings.workspace_id
              and wm.user_id = auth.uid()
        )
    );

-- ANN indexes need a fixed dimension, so add them once the model is chosen, e.g.:
-- create index product_embeddings_hnsw_768_idx
--     on public.product_embeddings
--     using hnsw ((embedding::vector(768)) vector_cosine_ops)
--     where embedding_model = 'gemini/gemini-embedding-001' and dimension = 768;
