-- Atomically replace the trend matches of one workspace product.
create or replace function public.replace_trend_product_matches(
    p_workspace_id uuid,
    p_product_id uuid,
    p_matches jsonb
)
returns table (upserted_count integer, deleted_count integer)
language plpgsql
security invoker
set search_path = ''
as $$
declare
    v_upserted integer;
    v_deleted integer;
begin
    if p_workspace_id is null or p_product_id is null
       or p_matches is null or pg_catalog.jsonb_typeof(p_matches) <> 'array' then
        raise exception 'workspace, product and a match array are required'
            using errcode = '22023';
    end if;

    -- Serialise writers of the same product until this transaction ends.
    perform pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(p_workspace_id::text || ':' || p_product_id::text, 0)
    );

    -- Records take their column types from the table itself.
    if exists (
        select 1
        from pg_catalog.jsonb_populate_recordset(
            null::public.trend_product_matches, p_matches
        ) as m
        where m.trend_id is null
           or m.match_score is null
           or m.match_score < 0
           or m.match_score > 1
    ) then
        raise exception 'each match needs a trend_id and a match_score from 0 to 1'
            using errcode = '22023';
    end if;

    -- Compared after casting, so differently formatted ids still collide.
    if exists (
        select 1
        from pg_catalog.jsonb_populate_recordset(
            null::public.trend_product_matches, p_matches
        ) as m
        group by m.trend_id
        having pg_catalog.count(*) > 1
    ) then
        raise exception 'trend_id values must be unique'
            using errcode = '22023';
    end if;

    delete from public.trend_product_matches as t
    where t.workspace_id = p_workspace_id
      and t.product_id = p_product_id
      and not exists (
          select 1
          from pg_catalog.jsonb_populate_recordset(
              null::public.trend_product_matches, p_matches
          ) as m
          where m.trend_id = t.trend_id
      );
    get diagnostics v_deleted = row_count;

    insert into public.trend_product_matches
        (workspace_id, trend_id, product_id, match_score, match_reason)
    select p_workspace_id, m.trend_id, p_product_id, m.match_score, m.match_reason
    from pg_catalog.jsonb_populate_recordset(
        null::public.trend_product_matches, p_matches
    ) as m
    on conflict (workspace_id, trend_id, product_id) do update
        set match_score = excluded.match_score,
            match_reason = excluded.match_reason;
    get diagnostics v_upserted = row_count;

    return query select v_upserted, v_deleted;
end;
$$;

revoke all on function public.replace_trend_product_matches(uuid, uuid, jsonb)
    from public, anon, authenticated;
grant execute on function public.replace_trend_product_matches(uuid, uuid, jsonb)
    to service_role;

notify pgrst, 'reload schema';
