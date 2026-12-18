alter table public.notifications
    add column if not exists dedupe_key text;

create unique index if not exists notifications_workspace_user_dedupe_idx
    on public.notifications (workspace_id, user_id, dedupe_key)
    where dedupe_key is not null;
