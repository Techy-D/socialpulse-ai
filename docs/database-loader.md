# Supabase demo data loader (DSV)

## What this implements

The loader follows `docs/database-mapping.md` and does not add or alter database tables.
The documented schema has no `comments` table, so demo comments are stored as `feedback`;
their one-to-one demo sentiment rows are stored in `sentiment_results`.

The schema has no `brands` table. The seed represents the two demo brands as two
workspaces. This is a mapping decision for the prototype and should be confirmed by MAV.

## Files

- `scripts/mock_data.py`: deterministic mock dataset (2 workspaces, 3 platform accounts
  per workspace, 100 posts per workspace, 10 feedback rows per post).
- `scripts/seed_data.py`: one-command loader.
- `scripts/verify_database.py`: database count checks.
- `backend/app/db/supabase_client.py`: secure service-role connection.
- `backend/app/db/batch_insert.py`: bounded batch upsert and error context.
- `backend/app/db/safe_reload.py`: parent-first, workspace-scoped, non-destructive reload.

## Required existing database state

1. The documented 12 tables and their constraints must already be migrated in Supabase.
2. `DEMO_OWNER_USER_ID` must identify a real row in `public.users`. The loader deliberately
   does not create Auth users or invent a user ID.
3. MAV should confirm that two demo workspaces are the approved representation of two brands.
4. The loader uses the service-role key and therefore must only run in a trusted local/server
   environment. Do not expose it to frontend code or commit `.env`.

The mapping document reports RLS enabled on 11 application tables but no policies returned
by its inspection query. Do not change RLS here; have MAV/SSB confirm the intended policies.
The service-role key is privileged and bypasses normal RLS checks.

## Configuration

Copy `.env.example` to repository-root `.env` and fill these values when credentials are
available:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`
- `DEMO_OWNER_USER_ID` (existing `public.users.id`, UUID)
- optionally `DEMO_BRAND_ONE_NAME` and `DEMO_BRAND_TWO_NAME`

`SUPABASE_ANON_KEY` may remain blank for this loader. Never commit `.env`.

## Commands (run from repository root)

Load / safely refresh the demo dataset:

```bash
python -m scripts.seed_data
```

Verify counts after loading:

```bash
python -m scripts.verify_database
```

The generated IDs and timestamps are deterministic. Re-running uses upserts and does not
delete rows, so it refreshes only records generated for these two demo workspaces. It is
not a transactional all-or-nothing operation: if a batch fails midway, fix the reported
problem and rerun the same command.

## Expected per-workspace counts

- 1 workspace member
- 3 social accounts (YouTube, Instagram, LinkedIn)
- 100 posts
- 100 post metric snapshots
- 1,000 feedback/comments
- 1,000 sentiment results
- 6 trends
- 2 products
- 6 trend-product matches
- 3 drafts

Across both demo workspaces: 200 posts and 2,000 feedback/comments.

## Not included (not present in documented schema)

Schedules, approvals, notifications, audit logs, and a separate comments table are not
seeded because they are absent from the 12-table database mapping. Do not add these tables
without agreement from the database owner.
