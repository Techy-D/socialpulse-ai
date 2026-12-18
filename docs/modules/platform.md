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

---

# Day 8: Publishing queue management

## Purpose

The publishing queue manages scheduled posts within a workspace. It allows authorized users to view scheduled posts, change their publication times, and drop scheduled posts.

The module builds on the existing draft approval and lifecycle system. It does not directly publish content to social platforms.

## Data flow

### Queue listing

1. The client requests the workspace publishing queue.
2. The API verifies authentication and workspace membership.
3. The service queries `schedules` for the workspace.
4. Optional filters are applied for date range, social account, and draft status.
5. Associated drafts are fetched from `drafts`.
6. The API returns the schedules with their associated draft data and pagination values.

### Rescheduling

1. The client submits a new timezone-aware publication timestamp.
2. The API validates that the timestamp is in the future.
3. The service calls `reschedule_schedule`.
4. The database checks owner/admin permission and locks the draft and schedule.
5. The schedule time is updated without changing the existing approval.
6. An audit entry is inserted.

### Dropping

1. The client submits a drop request with an optional comment.
2. The API verifies workspace membership.
3. The service calls `drop_scheduled_post`.
4. The database checks the schedule and draft state.
5. The existing `transition_draft_status` function transitions the draft to `discarded`.
6. All schedule rows for that draft in the workspace are deleted.

## Main files

| Component | Location |
|---|---|
| Queue API | `backend/app/api/v1/publishing_queue.py` |
| Queue service | `backend/app/services/publishing_queue.py` |
| Queue API tests | `backend/tests/test_publishing_queue_api.py` |
| Queue service tests | `backend/tests/test_publishing_queue_service.py` |
| SQL migration | `supabase/migrations/0015_reschedule_queue_operations.sql` |
| API contract | `docs/contracts/platform.md` |

## Database tables and functions

| Database object | Responsibility |
|---|---|
| `schedules` | Stores scheduled publication times and publishing metadata. |
| `drafts` | Stores draft content and lifecycle status. |
| `approvals` | Stores approval decisions and deadlines. |
| `workspace_members` | Determines workspace roles. |
| `audit_logs` | Records successful operations. |

Database functions:

- `public.reschedule_schedule`: updates a scheduled time and records an audit entry.
- `public.drop_scheduled_post`: transitions the draft to discarded and removes its schedule rows.
- `public.transition_draft_status`: performs the existing atomic draft lifecycle transition.

Both queue functions are executable by `service_role` only. The backend uses the service-role client; the key must never be exposed to the frontend.

## API endpoints

All paths are relative to `/api/v1`.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/workspaces/{workspace_id}/publishing-queue` | List scheduled posts with filters and pagination. |
| POST | `/workspaces/{workspace_id}/publishing-queue/{schedule_id}/reschedule` | Change a scheduled time. |
| POST | `/workspaces/{workspace_id}/publishing-queue/{schedule_id}/drop` | Drop a scheduled post. |

Refer to `docs/contracts/platform.md`, under Day 8, for request and response examples.

## How to test

Run these commands from the `backend` directory with the virtual environment active.

Run the focused tests:

```powershell
python -m pytest tests\test_publishing_queue_service.py tests\test_publishing_queue_api.py -v
```

Run Ruff on the module and tests:

```powershell
python -m ruff check app\api\v1\publishing_queue.py app\services\publishing_queue.py tests\test_publishing_queue_api.py tests\test_publishing_queue_service.py
```

The focused test suite previously passed with 12 tests, and Ruff reported no issues.

The Python tests use mocked database responses. Database function installation and permissions were separately checked in Supabase. Real schedule operations still require controlled integration testing.

## Known gaps and limitations

- Publishing limits and working-hours windows are not yet configured or enforced.
- The database does not enforce one schedule per draft.
- Dropping a post deletes its schedule rows, so schedule history is not retained in `schedules`.
- Queue listing does not return a total count or `has_more`.
- The queue module does not itself publish posts or communicate with platform APIs.
- Actual PostgreSQL operation tests against disposable records remain a separate integration-testing task.

## Handover notes

The module reuses the existing draft lifecycle instead of implementing a second approval or discard mechanism.

Rescheduling preserves the existing approval. It does not reset approval deadlines.

Dropping delegates authorization and lifecycle handling to the existing database transition function.

Future work should address configurable publishing limits, working hours, schedule uniqueness, and schedule-history retention without duplicating the existing lifecycle logic.


## Platform Security and Access Control

### Workspace authorization
- Workspace data endpoints must verify membership using `require_workspace`.
- Role-aware dependencies use `require_workspace_roles`.
- Supported human workspace roles are `owner`, `admin`, and `member`.
- Privileged operations must enforce their role policy at the API and database layers.
- The internal `system` actor is reserved for trusted backend operations.

### Audit logs
- Workspace members can read their workspace audit logs.
- Results are filtered by workspace ID.
- Results are ordered newest first and paginated.
- Access tokens and refresh tokens must never be returned in audit responses.

### API rate limiting
- API requests are limited per client IP and route.
- The default limit is 120 requests per 60-second window.
- Exceeding the limit returns HTTP 429 and a Retry-After header.
- Counters are process-local. Multi-worker production deployments require a shared rate-limit store.

### CORS
- Origins are configured through CORS_ORIGINS.
- Empty entries and wildcard origins are not accepted.
- Allowed methods: GET, POST, PUT, PATCH, DELETE, OPTIONS.
- Allowed headers: Authorization, Content-Type, apikey, x-client-info.

### Secret handling
- Supabase service-role keys remain backend-only.
- Social account tokens remain encrypted at rest.
- OAuth callbacks return connection status, never token values.
- Logs must not include authorization headers, access tokens, refresh tokens, API keys, or raw provider response bodies.
