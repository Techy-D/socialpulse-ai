-- Keep the latest Day 10 match details on each opportunity so they remain
-- available when trend_product_matches rows are replaced or removed.
-- Existing grants and RLS policies on public.opportunities are unchanged.

alter table public.opportunities
    add column if not exists match_score numeric
        constraint opportunities_match_score_range
        check (match_score is null or (match_score >= 0 and match_score <= 1)),
    add column if not exists match_reason text;

notify pgrst, 'reload schema';
