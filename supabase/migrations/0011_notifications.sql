begin;

-- ---------------------------------------------------------------------------
-- notifications: additive unique key to support composite FK from deliveries.
-- (id is already the PK, so (id, user_id) is trivially unique; this adds no
-- data changes and does not alter existing columns or policies.)
-- ---------------------------------------------------------------------------
do $$
begin
  if not exists (
    select 1
    from pg_constraint
    where conrelid = 'public.notifications'::regclass
      and conname = 'notifications_id_user_id_key'
  ) then
    alter table public.notifications
      add constraint notifications_id_user_id_key unique (id, user_id);
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- notification_preferences
-- One row per user; controls which channels are enabled.
-- ---------------------------------------------------------------------------
create table if not exists public.notification_preferences (
  user_id uuid primary key references public.users(id) on delete cascade,
  in_app_enabled boolean not null default true,
  email_enabled boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- notification_deliveries
-- Per-channel delivery tracking for rows in the existing public.notifications.
-- The composite FK guarantees deliveries.user_id equals the owning
-- notification's user_id.
-- ---------------------------------------------------------------------------
create table if not exists public.notification_deliveries (
  id uuid primary key default gen_random_uuid(),
  notification_id uuid not null,
  user_id uuid not null references public.users(id) on delete cascade,
  channel text not null,
  provider text not null default 'resend',
  status text not null default 'pending',
  attempts integer not null default 0,
  provider_message_id text,
  error_code text,
  last_attempt_at timestamptz,
  sent_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint notification_deliveries_notification_user_fkey
    foreign key (notification_id, user_id)
    references public.notifications (id, user_id)
    on delete cascade,
  constraint notification_deliveries_channel_check
    check (channel in ('email')),
  constraint notification_deliveries_status_check
    check (status in ('pending', 'sent', 'failed')),
  constraint notification_deliveries_attempts_check
    check (attempts >= 0),
  constraint notification_deliveries_notification_channel_key
    unique (notification_id, channel)
);

-- Lookup indexes (the unique constraint already indexes notification_id, channel)
create index if not exists notification_deliveries_user_id_status_idx
  on public.notification_deliveries (user_id, status);

create index if not exists notification_deliveries_status_created_idx
  on public.notification_deliveries (status, created_at);

create index if not exists notification_deliveries_pending_idx
  on public.notification_deliveries (created_at)
  where status = 'pending';

-- ---------------------------------------------------------------------------
-- RLS + privileges (backend-only access via service_role)
-- No policies are created: with RLS enabled and no policies, anon and
-- authenticated are denied; service_role bypasses RLS.
-- ---------------------------------------------------------------------------
alter table public.notification_preferences enable row level security;
alter table public.notification_deliveries enable row level security;

revoke all on table public.notification_preferences from anon, authenticated;
revoke all on table public.notification_deliveries from anon, authenticated;

grant select, insert, update, delete on table public.notification_preferences to service_role;
grant select, insert, update, delete on table public.notification_deliveries to service_role;

commit;
