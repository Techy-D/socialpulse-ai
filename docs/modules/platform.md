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

# Day 9: Scheduled publishing worker

The Day 9 worker adds an explicitly invoked publishing path alongside the Day 8 workspace publishing queue. The queue remains responsible for user-facing schedule listing, rescheduling and dropping. The worker receives a persisted schedule ID and loads the remaining publication context through the atomic claim RPC.

## Operation

The publish task is app.workers.publishing.publish_schedule. It claims a due schedule, verifies the linked draft is scheduled and approved, and checks retry timing and lease state. Claiming increments the total-attempt count and moves the draft to publishing. Publication is explicitly restricted to LinkedInMockAdapter. YouTube and Instagram are rejected before adapter construction.

On success, the worker calls finish_scheduled_publication with the mock provider ID and a simulated LinkedIn-style URL. The RPC persists provider_post_id, published_url and published_at on schedules and transitions the draft to published. On handled failure, the worker passes a short error code. Rate-limit errors may be retryable; other handled failures are terminal.

The retry task is app.workers.publishing.retry_failed_schedule. Operators pass only a schedule ID. The worker reads that schedule's retained fence and next_attempt_at, rejects missing/invalid/not-due/exhausted state, and asks retry_failed_publication to consume the fence. The RPC rechecks lifecycle, approval, attempt budget, due time and token atomically. After a successful failed-to-scheduled transition, the task invokes the normal publish path, which performs a new claim and gets a fresh lease token.

Attempts count total claims: the initial claim is attempt 1. The worker uses YOUTUBE_SYNC_MAX_RETRIES plus one as its total-attempt budget. The default is six total attempts; the supported setting maximum permits up to 21 total attempts, which is also the SQL ceiling.

## Manual invocation and dispatch

Celery imports app.workers.publishing so the tasks are available to a worker. The module import only registers task definitions; it does not publish anything. There is deliberately no publishing entry in celery_app.py's Beat schedule and no polling dispatcher or alternate automatic trigger.

From the backend environment, an operator can invoke:

    celery -A app.workers.celery_app:celery_app call app.workers.publishing.publish_schedule --args='["<schedule-uuid>"]'

For a due retained retry:

    celery -A app.workers.celery_app:celery_app call app.workers.publishing.retry_failed_schedule --args='["<schedule-uuid>"]'

The retry task does not accept a caller-supplied lease token. RPC errors are returned as stable sanitized statuses: retry_conflict, approval_rejected, schedule_missing, or database_error. Prechecks distinguish retry_not_due, retry_exhausted and retry_unavailable. No raw database details or token values are included in results or logs.

After the retry RPC succeeds, `execute_retry()` returns a worker-helper outcome. `retry_published` means the normal path acquired a fresh claim and returned a published result. `retry_scheduled_not_claimed` means the failed-to-scheduled transition succeeded but the subsequent claim returned no schedule; publication is unconfirmed and an operator can invoke `publish_schedule` again. `retry_publication_failed` means the transition succeeded but the publication path did not confirm publication. If its allowlisted `publication_status` is `persistence_pending`, the mock provider returned success while local result persistence failed, so reconciliation is required. These helper outcomes are distinct from the retry RPC's `status=scheduled` result and do not start automatic retries.

## Lease ambiguity and persistence failures

The claim RPC refuses schedules with residual token or expiry fields, including expired leases. A retryable failure is distinct: finish records failed, retains its attempt token, sets lease expiry to NULL and stores next_attempt_at. The retry RPC consumes that token once before returning the draft to scheduled.

If the process stops after the retry transition but before a new claim, the schedule remains recoverable through a manual publish_schedule invocation. If it stops after claim, the draft remains publishing with a lease. A provider call may have succeeded before local persistence failed; the worker returns persistence_pending and does not republish. Expired or otherwise ambiguous lease state requires explicit reconciliation rather than automatic replay.

## Validation and limitations

Worker tests use mocked schedule/RPC state and fake adapters; they do not prove PostgreSQL row-lock behavior. Migration 0026 has not been applied or validated against a disposable PostgreSQL instance in this work. No live provider calls were made. LinkedIn is simulation-only, so its generated provider ID/URL are not a real social post. There is no automatic scheduled dispatch; an operator or separately approved operational process must invoke tasks.

# Day 9: Scheduled publishing worker

The Day 9 worker adds an explicitly invoked publishing path alongside the Day 8 workspace publishing queue. The queue remains responsible for user-facing schedule listing, rescheduling and dropping. The worker receives a persisted schedule ID and loads the remaining publication context through the atomic claim RPC.

## Operation

The publish task is app.workers.publishing.publish_schedule. It claims a due schedule, verifies the linked draft is scheduled and approved, and checks retry timing and lease state. Claiming increments the total-attempt count and moves the draft to publishing. Publication is explicitly restricted to LinkedInMockAdapter. YouTube and Instagram are rejected before adapter construction.

On success, the worker calls finish_scheduled_publication with the mock provider ID and a simulated LinkedIn-style URL. The RPC persists provider_post_id, published_url and published_at on schedules and transitions the draft to published. On handled failure, the worker passes a short error code. Rate-limit errors may be retryable; other handled failures are terminal.

The retry task is app.workers.publishing.retry_failed_schedule. Operators pass only a schedule ID. The worker reads that schedule's retained fence and next_attempt_at, rejects missing/invalid/not-due/exhausted state, and asks retry_failed_publication to consume the fence. The RPC rechecks lifecycle, approval, attempt budget, due time and token atomically. After a successful failed-to-scheduled transition, the task invokes the normal publish path, which performs a new claim and gets a fresh lease token.

Attempts count total claims: the initial claim is attempt 1. The worker uses YOUTUBE_SYNC_MAX_RETRIES plus one as its total-attempt budget. The default is six total attempts; the supported setting maximum permits up to 21 total attempts, which is also the SQL ceiling.

## Manual invocation and dispatch

Celery imports app.workers.publishing so the tasks are available to a worker. The module import only registers task definitions; it does not publish anything. There is deliberately no publishing entry in celery_app.py's Beat schedule and no polling dispatcher or alternate automatic trigger.

From the backend environment, an operator can invoke:

    celery -A app.workers.celery_app:celery_app call app.workers.publishing.publish_schedule --args='["<schedule-uuid>"]'

For a due retained retry:

    celery -A app.workers.celery_app:celery_app call app.workers.publishing.retry_failed_schedule --args='["<schedule-uuid>"]'

The retry task does not accept a caller-supplied lease token. RPC errors are returned as stable sanitized statuses: retry_conflict, approval_rejected, schedule_missing, or database_error. Prechecks distinguish retry_not_due, retry_exhausted and retry_unavailable. No raw database details or token values are included in results or logs.

After the retry RPC succeeds, `execute_retry()` returns a worker-helper outcome. `retry_published` means the normal path acquired a fresh claim and returned a published result. `retry_scheduled_not_claimed` means the failed-to-scheduled transition succeeded but the subsequent claim returned no schedule; publication is unconfirmed and an operator can invoke `publish_schedule` again. `retry_publication_failed` means the transition succeeded but the publication path did not confirm publication. If its allowlisted `publication_status` is `persistence_pending`, the mock provider returned success while local result persistence failed, so reconciliation is required. These helper outcomes are distinct from the retry RPC's `status=scheduled` result and do not start automatic retries.

## Lease ambiguity and persistence failures

The claim RPC refuses schedules with residual token or expiry fields, including expired leases. A retryable failure is distinct: finish records failed, retains its attempt token, sets lease expiry to NULL and stores next_attempt_at. The retry RPC consumes that token once before returning the draft to scheduled.

If the process stops after the retry transition but before a new claim, the schedule remains recoverable through a manual publish_schedule invocation. If it stops after claim, the draft remains publishing with a lease. A provider call may have succeeded before local persistence failed; the worker returns persistence_pending and does not republish. Expired or otherwise ambiguous lease state requires explicit reconciliation rather than automatic replay.

## Validation and limitations

Worker tests use mocked schedule/RPC state and fake adapters; they do not prove PostgreSQL row-lock behavior. Migration 0026 has not been applied or validated against a disposable PostgreSQL instance in this work. No live provider calls were made. LinkedIn is simulation-only, so its generated provider ID/URL are not a real social post. There is no automatic scheduled dispatch; an operator or separately approved operational process must invoke tasks.

# Platform module: security and access control (Day 12)

## Data flow

Rate limit (per IP) -> Supabase token check -> membership or role check -> handler. The handler uses the service role, so each query must filter by the verified workspace. Log redaction is installed in `app/main.py` and `app/workers/celery_app.py`.

Draft transitions (including discard and drop) are also role-checked inside the database function.

## Endpoints and checks

| Endpoint | Check | Test |
|---|---|---|
| GET `/api/v1/health` | public | test_health.py |
| GET `/api/v1/protected` | signed in; returns no workspace data | test_workspace_isolation.py (401) |
| GET `/api/v1/supabase/connection` | signed in; returns no workspace data | test_workspace_isolation.py (401) |
| POST `/api/v1/workspaces/{workspace_id}/youtube/oauth/authorize` | owner/admin | test_workspace_isolation.py, test_role_permissions.py |
| GET `/api/v1/youtube/oauth/callback` | single-use OAuth state, then membership and role | test_workspace_membership.py |
| GET `/api/v1/workspaces/{workspace_id}/sync-jobs` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/sync-jobs/{job_id}` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/notifications` | signed in; rows filtered by user_id | test_workspace_isolation.py (401), test_notifications_api.py |
| PATCH `/api/v1/notifications/{notification_id}/read` | signed in; rows filtered by user_id | test_workspace_isolation.py (401), test_notifications_api.py |
| GET `/api/v1/notifications/preferences` | signed in; rows filtered by user_id | test_workspace_isolation.py (401), test_notifications_api.py |
| PUT `/api/v1/notifications/preferences` | signed in; rows filtered by user_id | test_workspace_isolation.py (401), test_notifications_api.py |
| GET `/api/v1/notifications/deliveries` | signed in; rows filtered by user_id | test_workspace_isolation.py (401), test_notifications_api.py |
| POST `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/transitions` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/drafts` | workspace member | test_workspace_isolation.py |
| PATCH `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}` | workspace member | test_workspace_isolation.py |
| DELETE `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/review` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/regenerate` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/versions` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/drafts/{draft_id}/compare` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/analytics/habits` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/analytics/strategy` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/analytics/products/{product_id}/performance` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/analytics/topics/{topic}/performance` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/posts/{post_id}/diagnosis` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/dashboard/overview` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/publishing-queue/{schedule_id}/reschedule` | owner/admin | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/publishing-queue/{schedule_id}/drop` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/publishing-queue` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/audience/themes` | signed in; returns no workspace data | test_workspace_isolation.py (401) |
| POST `/api/v1/workspaces/{workspace_id}/images/analyze` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/alerts/negative-sentiment/evaluate` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/audit-logs` | owner/admin | test_workspace_isolation.py, test_role_permissions.py |
| POST `/api/v1/workspaces/{workspace_id}/images/generate` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/products/{product_id}/relevance` | workspace member | test_workspace_isolation.py |
| GET `/api/v1/workspaces/{workspace_id}/opportunities` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/opportunities/{opportunity_id}/accept` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/opportunities/{opportunity_id}/reject` | workspace member | test_workspace_isolation.py |
| POST `/api/v1/workspaces/{workspace_id}/opportunities/{opportunity_id}/generate-drafts` | workspace member | test_workspace_isolation.py |

## How to test

```bash
pytest tests/test_log_redaction.py tests/test_workspace_isolation.py \
       tests/test_role_permissions.py tests/test_api_rate_limit.py
```

## Deployment step

Apply `supabase/migrations/0027_audit_logs_admin_only.sql`.

## Known gaps

- Rate limit counters are per process; a shared Redis store would be needed for several workers.
- Redaction is pattern-based.
- The isolation test covers non-members. It does not try another workspace's object ID under the caller's own workspace.
- Migration 0027 has no automated test.

# Day 10: Post-publication monitoring schedule

The existing Celery app includes `app.workers.post_monitoring` and one Beat entry named
`monitor-published-post-metrics`. Configure `POST_MONITORING_INTERVAL_SECONDS` from 60 to
86400 seconds; the default is 3600 seconds. Beat expires queued work after one cadence. The
task pages social accounts to collect distinct workspace IDs, then calls the existing
`monitor_workspace_posts` service and returns nested workspace summaries with per-post results.
Provider or database failures produce `partial_failure`/`failed` statuses instead of successful
completion. Celery is configured without a result backend, so task return data is not retained
for later retrieval; worker logs/monitoring must be used operationally.

Run one Beat process. A renewable Redis lease on the broker prevents overlapping tasks while
healthy. Lease loss stops the task between workspaces. An in-flight workspace can continue
during a Redis outage, so strict database fencing is not guaranteed. Message expiry limits
stale queued deliveries.
The service uses migration 0029's service-role-only snapshot RPC. It locks the
post and account, rechecks ownership, and inserts or compares the immutable snapshot in
one transaction. PostgreSQL execution and concurrency have not been verified in this
environment.
