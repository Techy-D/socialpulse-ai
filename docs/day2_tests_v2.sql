-- =====================================================================
-- day2_tests_v2.sql | SocialPulse AI | Day 2 | MAV
-- Matches the real Day 1 schema. Save as docs/day2_tests_v2.sql
-- Run ONE block at a time in Supabase SQL Editor (as postgres).
-- =====================================================================


-- =====================================================================
-- SECTION 1: VERIFY (after PART 2 and PART 3 of the migration)
-- =====================================================================

-- 1.1 RLS on for every table. EXPECT: every row true
select tablename, rowsecurity from pg_tables
where schemaname = 'public' order by rowsecurity, tablename;

-- 1.2 All policies
select tablename, policyname, cmd from pg_policies
where schemaname = 'public' order by tablename, policyname;

-- 1.3 Browser roles must have NO write rights. EXPECT: 0 rows
select grantee, table_name, privilege_type
from information_schema.role_table_grants
where table_schema = 'public' and grantee in ('anon','authenticated')
  and privilege_type in ('INSERT','UPDATE','DELETE','TRUNCATE');

-- 1.4 anon has nothing. EXPECT: 0 rows
select table_name, privilege_type from information_schema.role_table_grants
where table_schema = 'public' and grantee = 'anon';

-- 1.5 Token columns hidden from the browser. EXPECT: 0 rows
select column_name, privilege_type from information_schema.column_privileges
where table_schema = 'public' and table_name = 'social_accounts'
  and grantee = 'authenticated'
  and column_name in ('access_token_enc','refresh_token_enc');


-- =====================================================================
-- SECTION 2: TEST DATA (skip any step you already did)
-- =====================================================================

-- 2.1 users (create a@test.com and b@test.com in Authentication > Users first)
select id, email from public.users order by email;

-- If 2.1 shows no rows, copy them over:
insert into public.users (id, email)
select id, email from auth.users
on conflict (id) do nothing;

-- 2.2 workspaces (skip if "TEST Brand A/B" already exist)
with a as (select id from public.users where email = 'a@test.com'),
w as (insert into public.workspaces (name, owner_id)
      select 'TEST Brand A', id from a returning id, owner_id)
insert into public.workspace_members (workspace_id, user_id, role)
select id, owner_id, 'owner' from w;

with b as (select id from public.users where email = 'b@test.com'),
w as (insert into public.workspaces (name, owner_id)
      select 'TEST Brand B', id from b returning id, owner_id)
insert into public.workspace_members (workspace_id, user_id, role)
select id, owner_id, 'owner' from w;

-- 2.3 one social account per test brand
insert into public.social_accounts
  (workspace_id, platform, account_name, platform_account_id, access_token_enc)
select id, 'youtube', 'TEST acct ' || name, 'test-acct-' || name, 'ENCRYPTED_PLACEHOLDER'
from public.workspaces
where name in ('TEST Brand A', 'TEST Brand B');

-- 2.4 one post per test account
insert into public.posts (social_account_id, content, post_type)
select id, 'Test post for ' || account_name, 'video'
from public.social_accounts
where account_name like 'TEST acct %';

-- 2.5 one notification per test user (needs notifications table from PART 1)
insert into public.notifications (workspace_id, user_id, type, title)
select w.id, m.user_id, 'test', 'Hello ' || w.name
from public.workspaces w
join public.workspace_members m on m.workspace_id = w.id
where w.name in ('TEST Brand A', 'TEST Brand B');

-- 2.6 confirm. EXPECT: 2 rows (Brand A / a@test.com, Brand B / b@test.com)
select w.name, m.role, u.email
from public.workspaces w
join public.workspace_members m on m.workspace_id = w.id
join public.users u on u.id = m.user_id
where w.name like 'TEST Brand %';

-- Get the two user ids for the tests below
select id, email from public.users where email in ('a@test.com','b@test.com');


-- =====================================================================
-- SECTION 3: ISOLATION TESTS (each block on its own; replace <USER_A>/<USER_B>)
-- Needs PART 2 + PART 3 done. Write PASS/FAIL in docs/rls-test.md
-- =====================================================================

-- TEST 1A: A sees only A. EXPECT: workspaces 1, posts 1, accounts 1, notifications 1
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<USER_A>"}', true);
select 'workspaces' as what, count(*) from public.workspaces
union all select 'posts', count(*) from public.posts
union all select 'accounts', count(*) from public.social_accounts
union all select 'notifications', count(*) from public.notifications;
rollback;

-- TEST 1B: B sees only Brand B. EXPECT: one row "TEST Brand B"
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<USER_B>"}', true);
select name from public.workspaces;
rollback;

-- TEST 2: tokens hidden. EXPECT: ERROR permission denied
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<USER_A>"}', true);
select access_token_enc from public.social_accounts;
rollback;

-- TEST 2B: safe columns still work. EXPECT: 1 row
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<USER_A>"}', true);
select id, platform, account_name from public.social_accounts;
rollback;

-- TEST 3: writes blocked. EXPECT: ERROR permission denied
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<USER_A>"}', true);
update public.posts set content = 'hacked';
rollback;

-- TEST 4: anonymous blocked. EXPECT: ERROR permission denied
begin;
set local role anon;
select count(*) from public.posts;
rollback;

-- TEST 5: A cannot read B's notifications. EXPECT: 0 rows
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<USER_A>"}', true);
select * from public.notifications where user_id = '<USER_B>';
rollback;

-- TEST 6: user with no workspace sees nothing. EXPECT: 0
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"00000000-0000-0000-0000-000000000000"}', true);
select count(*) from public.posts;
rollback;


-- =====================================================================
-- SECTION 4: TOKEN ENCRYPTION CHECK
-- =====================================================================

-- 4.1 create a test account. Copy the returned id.
insert into public.social_accounts
  (workspace_id, platform, account_name, platform_account_id)
select id, 'youtube', 'TEST token acct', 'test-token-acct'
from public.workspaces
order by (name = 'TEST Brand A') desc, created_at
limit 1
returning id;

-- 4.2 now run in the terminal, from backend/:
--     python scripts/try_token_store.py <ID_FROM_4.1>
--     EXPECT: saved (encrypted) / access matches: True / refresh matches: True

-- 4.3 database must hold ciphertext. EXPECT: all true, preview starts gAAAAA
select id,
       left(access_token_enc, 12)                 as preview,
       access_token_enc like 'gAAAAA%'            as looks_encrypted,
       access_token_enc <> 'my-fake-access-token' as not_plaintext,
       refresh_token_enc like 'gAAAAA%'           as refresh_encrypted
from public.social_accounts
where platform_account_id = 'test-token-acct';


-- =====================================================================
-- SECTION 5: CLEAN UP (run when finished). Deletes children first because
-- the Day 1 foreign keys may not cascade.
-- =====================================================================
delete from public.post_metrics
where post_id in (select p.id from public.posts p
  join public.social_accounts sa on sa.id = p.social_account_id
  where sa.account_name like 'TEST %');
delete from public.posts
where social_account_id in (select id from public.social_accounts where account_name like 'TEST %');
delete from public.social_accounts where account_name like 'TEST %';
delete from public.notifications
where workspace_id in (select id from public.workspaces where name like 'TEST Brand %');
delete from public.workspaces where name like 'TEST Brand %';
