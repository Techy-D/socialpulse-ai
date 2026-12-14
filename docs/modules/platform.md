# Platform module: notifications (Day 5)

## Purpose

In-app notifications with optional email delivery through Resend, per-user
channel preferences, and delivery tracking.

## Data flow

1. A backend caller invokes `dispatch_notification(client, current_user, workspace_id, type, title, ...)`.
2. `create_notification` always persists the canonical record.
3. The recipient is taken from `current_user["email"]`. If missing or invalid,
   email is skipped and the in-app record is kept.
4. `send_notification_email` checks `email_enabled`, creates or fetches the
   idempotent delivery row, calls Resend, then marks it `sent` or `failed`.
5. The user reads notifications and delivery metadata through the API.

## Tables

- `notifications` (existing, owner-only SELECT policy).
- `notification_preferences`: `user_id`, `in_app_enabled`, `email_enabled`, timestamps.
- `notification_deliveries`: one row per `(notification_id, channel)`;
  composite FK keeps delivery `user_id` equal to the notification owner.

New tables have RLS enabled, no anon/authenticated privileges, and service-role
access only.

## Endpoints

See `docs/contracts/platform.md` (Day 5). Summary: list, mark read,
get/put preferences, list deliveries.

## Configuration

`RESEND_API_KEY`, `RESEND_FROM_EMAIL`, `FRONTEND_BASE_URL`. Without the first
two, email deliveries are recorded as `failed` with `missing_configuration`.
**Email delivery has not been verified against Resend with real credentials.**

## How to test

From `backend/`:

```bash
pytest tests/test_notifications.py tests/test_notification_email.py \
       tests/test_notifications_api.py tests/test_notification_dispatch.py
```

All tests use fakes; no network or Supabase is needed.

## Known gaps

- `dispatch_notification` is not called by any feature yet.
- `in_app_enabled` is stored but not enforced: `GET /notifications` returns all
  of the user's notifications. Enforce it in the list query or the frontend.
- Retry after an ambiguous timeout can send a duplicate email (new idempotency
  key after a recorded failure).
- No claim step: truly concurrent sends for one pending delivery may both attempt.
- Notification `actions` are stored and returned but never rendered in email.
- No automatic retry job for failed deliveries.
- If email handling raises a database error after creation, the notification
  persists but the caller gets the exception rather than a result.
