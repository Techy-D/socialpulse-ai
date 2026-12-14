# Platform contract: job infrastructure and scheduled YouTube sync

Day 4. This describes how connected YouTube accounts are synced on a schedule, how
sync jobs are tracked, and how to read a job's status.

## Components

| Piece | Location |
|---|---|
| Celery app, broker/TLS, Beat schedule | `backend/app/workers/celery_app.py` |
| Tasks: `dispatch_youtube_syncs`, `sync_youtube_account` | `backend/app/workers/youtube_sync.py` |
| Job tracking and dispatch | `backend/app/services/sync_jobs.py` |
| One sync run (fetch, persist, error mapping) | `backend/app/services/youtube_sync.py` |
| Status endpoint | `backend/app/api/v1/sync_jobs.py` |
| Migrations | `0007_posts_platform_post_id.sql`, `0008_sync_jobs.sql` |

The FastAPI process does **not** start Redis, a worker or Beat. They are separate processes.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `CELERY_BROKER_URL` | `redis://localhost:6379/0` | Redis broker. Use the `rediss://` URL from Upstash. |
| `CELERY_REDIS_SSL_CERT_REQS` | `required` | TLS verification for `rediss://` URLs: `required`, `optional` or `none`. |
| `YOUTUBE_SYNC_DISPATCH_INTERVAL_SECONDS` | `21600` (6 h) | How often Beat runs the dispatcher. |
| `YOUTUBE_SYNC_MIN_INTERVAL_SECONDS` | `3600` (1 h) | An account that synced successfully within this window is skipped. |
| `YOUTUBE_SYNC_ACTIVE_JOB_TIMEOUT_SECONDS` | `7200` | Jobs still active after this long are failed as `timed_out`. |
| `YOUTUBE_SYNC_POST_LIMIT` | `50` | Latest posts fetched per sync (1 to 500). |
| `YOUTUBE_SYNC_MAX_RETRIES` | `5` | Retries per job after the first attempt. |
| `YOUTUBE_SYNC_RETRY_BACKOFF_SECONDS` | `30` | Base delay for exponential backoff. |
| `YOUTUBE_SYNC_RETRY_BACKOFF_MAX_SECONDS` | `600` | Backoff ceiling. |

Existing variables (Supabase, Google OAuth, `TOKEN_ENCRYPTION_KEY`) are reused unchanged.
Never commit real values.

## Starting the processes

Run from the `backend` directory with the virtual environment active.

```powershell
# API
python -m uvicorn app.main:app --reload

# Worker (Windows: --pool=solo is required)
celery -A app.workers.celery_app:celery_app worker --loglevel=INFO --pool=solo

# Beat: exactly one instance
celery -A app.workers.celery_app:celery_app beat --loglevel=INFO

# Trigger one dispatch now (optional)
celery -A app.workers.celery_app:celery_app call app.workers.youtube_sync.dispatch_youtube_syncs
```

## Schedule

Beat runs `dispatch_youtube_syncs` every `YOUTUBE_SYNC_DISPATCH_INTERVAL_SECONDS`.
The dispatcher:

1. fails jobs stuck in an active state past `YOUTUBE_SYNC_ACTIVE_JOB_TIMEOUT_SECONDS`
   (`timed_out`);
2. lists YouTube `social_accounts` that have a stored refresh token;
3. skips accounts that succeeded within `YOUTUBE_SYNC_MIN_INTERVAL_SECONDS`;
4. inserts a `queued` `sync_jobs` row per remaining account and enqueues
   `sync_youtube_account(job_id)`.

A partial unique index allows only one `queued`/`running`/`retrying` job per account, so a
second dispatcher (or a second Beat) cannot double-queue an account. If enqueueing fails the
job is marked `failed` with `enqueue_failed`.

## Sync functions

- `dispatch_youtube_syncs()`: periodic dispatcher described above.
- `sync_youtube_account(job_id)`: loads the job, marks it `running`, then:
  1. reads the stored encrypted tokens through `get_tokens_for_adapter`;
  2. calls `YouTubeAdapter.fetch_posts` (default 50) and `fetch_metrics`; a 401
     (`AdapterAuthError`) triggers one `refresh_and_store_tokens` and one retry;
  3. upserts posts on `(social_account_id, platform_post_id)`;
  4. upserts one metric row per post on `(post_id, recorded_at)`.
- Missing, private or deleted videos produce no metric row. Hidden counts (`null`) are stored
  as `0`; negative values are clamped to `0`. Comments are not synced.
- `recorded_at` is the job's `snapshot_at`, set once at dispatch and reused by every retry.
  Re-running a job rewrites the same rows. A later scheduled run adds a new snapshot.

## Job status lifecycle

```
queued -> running -> succeeded
             |
             +-> retrying -> running -> ... -> succeeded | failed
             |
             +-> failed
```

`attempts` is the number of attempts started. `started_at` is set on the first attempt;
`finished_at` is set only on `succeeded` or `failed`. Status is persisted at each step, so a
job stays queryable across retries. Enqueueing a job does not mean it completed.

## Retry behavior

Retries use exponential backoff with jitter: the delay is uniform in `[c/2, c]` where
`c = min(MAX, BASE * 2^retries)`. At most `YOUTUBE_SYNC_MAX_RETRIES` retries are made.

| `error_code` | Retried | Meaning |
|---|---|---|
| `rate_limited` | yes | YouTube quota or rate limit |
| `youtube_unavailable` | yes | Network failure or unusable YouTube response |
| `token_refresh_failed` | yes | Google token refresh failed transiently |
| `network_error` | yes | HTTP error talking to Supabase or Google |
| `database_error` | yes | Supabase rejected a request |
| `reauthorization_required` | no | Refresh token missing or revoked; the user must reconnect |
| `permission_denied` | no | YouTube forbids the request |
| `auth_failed` | no | Access token still rejected after a refresh |
| `server_configuration_error` | no | Encryption or OAuth configuration problem |
| `account_not_found` | no | The account row was removed |
| `internal_error` | no | Unexpected error |
| `enqueue_failed` | n/a | Set by the dispatcher when the broker rejected the task |
| `timed_out` | n/a | Set by the dispatcher for jobs stuck active |

Only short codes are stored. Exception messages, tokens and response bodies are never saved
or returned.

## API

`GET /api/v1/workspaces/{workspace_id}/sync-jobs/{job_id}`

Requires a bearer token and workspace membership (`require_workspace`). The job must belong
to the requested workspace; otherwise the response is `404`, the same as an unknown job.
`403` is returned to non-members, `503` if the database is unreachable.

Example response (`fixtures/platform/sync_job_status.json`):

```json
{
  "id": "8f14e45f-ceea-467a-9575-0f1b8d2b4c3a",
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "social_account_id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
  "platform": "youtube",
  "status": "succeeded",
  "attempts": 2,
  "scheduled_at": "2026-12-11T06:00:00Z",
  "started_at": "2026-12-11T06:00:02Z",
  "finished_at": "2026-12-11T06:03:41Z",
  "error_code": null,
  "posts_synced": 50,
  "metrics_synced": 48
}
```

## Normalized YouTube data

Post (`fixtures/platform/youtube_posts.normalized.json`):

```json
{
  "id": "AbCdEfGhIjK",
  "platform": "youtube",
  "title": "Launch day recap",
  "description": "What we shipped this week.",
  "published_at": "2026-12-01T09:30:00Z",
  "url": "https://www.youtube.com/watch?v=AbCdEfGhIjK"
}
```

Metrics (`fixtures/platform/youtube_metrics.normalized.json`), keyed by video id. The adapter
returns `null` for counts YouTube hides; the sync stores them as `0`.

```json
{
  "AbCdEfGhIjK": { "views": 1520, "likes": 87, "comments": 12 },
  "LmNoPqRsTuV": { "views": 340, "likes": null, "comments": null }
}
```

Stored mapping: `posts.platform_post_id` = video id, `posts.content` = title plus description,
`posts.post_type` = `video`, `posts.published_at` = `published_at`. `posts.status` is left to
the database default. `post_metrics` gets `views`, `likes`, `comments` and `recorded_at`
(`shares`, `reach`, `impressions` keep their default `0`).

## Local Windows development

- Run the worker with `--pool=solo`. Celery's default prefork pool does not work on Windows.
  Solo runs one task at a time, which is fine for development.
- Redis is not hosted by the API. Use an Upstash database (`rediss://...`), or run a local
  Redis through Docker or WSL (`redis://localhost:6379/0`).
- Beat writes a `celerybeat-schedule` file in the working directory; add it to `.gitignore`.

## Production

- Run workers on Linux (a VM, Docker or WSL) with the default prefork pool.
- Run **exactly one** Beat instance. Two Beats would dispatch twice; the one-active-job index
  prevents duplicate jobs, but the extra dispatch wastes work.
- Run the API, workers and Beat as separate supervised processes with restart policies.
- Upstash charges per Redis command and Celery polls Redis continuously; check that your plan
  covers an always-running worker and Beat.
- The service-role key and Google client secret must exist only in the worker and API
  environments.

## Limitations

- Comments are not synced.
- Posts removed from YouTube are not deleted from `posts`; their old rows stay unchanged.
- A generic adapter failure is retried even when it is not transient (for example an account
  with several channels); the retry cap bounds it.
- There is no API to list jobs or trigger a sync; job ids come from the dispatcher.


---

## Day 5: Notifications

All endpoints require an authenticated user. The user ID always comes from the
authenticated session, never from request bodies or query parameters. Paths
below are relative to the API v1 prefix. Every query filters by the
authenticated user ID because the backend uses the service-role client.

### Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/notifications` | List own notifications, newest first. Query: `limit` (1-100, default 20), `offset` (0-100000, default 0). |
| PATCH | `/notifications/{notification_id}/read` | Mark own notification read. Idempotent; keeps the original `read_at`. 404 if missing or not owned. |
| GET | `/notifications/preferences` | Own preferences; defaults (both true) if no row exists. |
| PUT | `/notifications/preferences` | Body: `in_app_enabled`, `email_enabled` (strict booleans; extra fields rejected with 422). |
| GET | `/notifications/deliveries` | List own email delivery metadata. Same pagination as above. |

There is no endpoint to create notifications, send email, or supply a recipient.

Errors: 401 unauthenticated, 404 missing/not owned, 422 validation, 400 service
validation error, 503 generic database/service failure (no internal details).

### Service functions

- `notifications.py`: `get_notification_preferences`, `update_notification_preferences`,
  `create_notification`, `create_email_delivery`, `update_email_delivery`.
- `notification_email.py`: `send_notification_email(client, notification, recipient_email, http_client=None) -> EmailSendResult`.
- `notification_dispatch.py`: `dispatch_notification(client, current_user, workspace_id, type, title, ...) -> DispatchResult`.
  Persists the notification, then emails the authenticated user's own address.

### Preferences

- `in_app_enabled`: intended to control frontend visibility. It never affects persistence.
- `email_enabled`: enforced by the email service. When false, email is `skipped`.
- The canonical notification is always persisted.

### Delivery statuses

`pending` -> `sent` | `failed`. `sent` is terminal and never resent. `pending`
and `failed` deliveries are retried on the next send. `attempts` counts
recorded outcomes. Channel is `email`; provider is `resend`.

Error codes: `missing_configuration`, `provider_timeout`, `network_error`,
`malformed_response`, `http_<status>`.

Dispatch results: `email.status` is `sent`, `failed`, `skipped` (preference
disabled) or `already_sent`. When the user has no usable email,
`email_attempted` is false with `email_skipped_reason` `missing_email` or
`invalid_email`.

### Example: notification

```json
{
  "id": "11111111-1111-1111-1111-111111111111",
  "workspace_id": "44444444-4444-4444-4444-444444444444",
  "type": "post_published",
  "title": "Post published",
  "body": "Your post is live.",
  "actions": [],
  "entity_type": "post",
  "entity_id": "55555555-5555-5555-5555-555555555555",
  "read_at": null,
  "created_at": "2026-01-01T00:00:00Z"
}
```

### Example: list response

```json
{ "items": [], "limit": 20, "offset": 0, "has_more": false }
```

### Example: delivery

```json
{
  "id": "33333333-3333-3333-3333-333333333333",
  "notification_id": "11111111-1111-1111-1111-111111111111",
  "channel": "email",
  "provider": "resend",
  "status": "failed",
  "attempts": 1,
  "error_code": "http_422",
  "last_attempt_at": "2026-01-01T00:00:05Z",
  "sent_at": null,
  "created_at": "2026-01-01T00:00:00Z",
  "updated_at": "2026-01-01T00:00:05Z"
}
```

`user_id` and `provider_message_id` are intentionally not exposed.
---

# Day 6 � Draft approval and lifecycle

This section describes the lifecycle of generated drafts, approval decisions, role-based
permissions, and audit logging.

## Components

| Piece | Location |
|---|---|
| Lifecycle service | `backend/app/services/approval_state_machine.py` |
| Draft transition API | `backend/app/api/v1/draft_transitions.py` |
| API router registration | `backend/app/api/v1/router.py` |
| Atomic database transition function | `public.transition_draft_status` |
| Database migration | `0010_approval_state_machine.sql` |
| Success fixture | `fixtures/platform/draft_transition_success.json` |
| Conflict fixture | `fixtures/platform/draft_transition_conflict.json` |
| Service tests | `backend/tests/test_approval_state_machine_service.py` |
| API tests | `backend/tests/test_draft_transitions_api.py` |

The database function is the authoritative source for transition validation and
approval/audit updates. The API does not update draft statuses directly.

## Draft status lifecycle

The supported statuses are:

- `draft`: Newly created draft.
- `awaiting_approval`: Submitted for review.
- `approved`: Approved by an authorized reviewer.
- `scheduled`: Approved draft scheduled for publication.
- `publishing`: Publication is in progress.
- `published`: Successfully published.
- `failed`: Publication attempt failed.
- `rejected`: Approval was rejected.
- `rescheduled`: Approval or scheduling was deferred.
- `discarded`: Draft was discarded.

Allowed transitions:

```text
draft -> awaiting_approval | discarded

awaiting_approval -> approved | rejected | rescheduled | discarded

approved -> scheduled | discarded

scheduled -> publishing | rescheduled | discarded

publishing -> published | failed

failed -> scheduled | discarded

rejected -> draft | discarded

rescheduled -> awaiting_approval | discarded

published -> (terminal)
discarded -> (terminal)
```

Any transition outside this graph is rejected. The database function also checks
the actor's workspace membership and role.

## Approval and permission rules

Workspace roles are `owner`, `admin` and `member`.

- Owners and admins can perform graph-valid lifecycle transitions.
- Members can submit their own drafts for approval.
- Members can return their own rejected drafts to `draft`.
- A requester cannot approve their own approval request.
- A system actor is reserved for service-role operations in the database function.
- API requests always use the authenticated user's ID as the actor.

When a draft enters `awaiting_approval`, a pending approval record is created.
Approval decisions update the corresponding pending approval record.

Discarding a draft closes its pending approval as `dropped`.

## API

`POST /api/v1/workspaces/{workspace_id}/drafts/{draft_id}/transitions`

Requires a valid bearer token and workspace membership through `require_workspace`.
The draft must belong to the requested workspace.

Request:

```json
{
  "to_status": "awaiting_approval",
  "comment": "Ready for review"
}
```

Successful response (`200 OK`):

```json
{
  "draft_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "from_status": "draft",
  "to_status": "awaiting_approval",
  "actor_role": "member",
  "approval_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
  "updated_at": "2026-12-12T10:00:00+00:00"
}
```

The `comment` field is optional and limited to 2,000 characters. Extra request fields
are rejected.

## Error responses

| HTTP status | Meaning |
|---|---|
| `401` | Missing or invalid authentication |
| `403` | User is not a workspace member or lacks transition permission |
| `404` | Draft does not exist in the requested workspace |
| `409` | Requested lifecycle transition is not allowed |
| `422` | Invalid UUID, unsupported status, or invalid request body |
| `503` | Database or workspace verification service unavailable |

Error responses do not expose internal database messages.

## Atomic updates and audit logging

All lifecycle changes are delegated to the PostgreSQL function
`public.transition_draft_status`.

Within one database transaction, the function:

1. Locks the target draft row.
2. Checks that the draft belongs to the supplied workspace.
3. Validates the requested transition.
4. Checks the actor's workspace role and approval permissions.
5. Updates the draft status.
6. Creates or updates the relevant approval record.
7. Inserts an audit log entry.

Every successful transition records a `draft.status_changed` action in `audit_logs`.
The audit details include the previous status, new status, actor role, approval reference
when applicable, and comment.

If a transition fails, its database changes are rolled back. The draft, approval and
audit updates therefore remain consistent.

The function is `SECURITY DEFINER` and executable by `service_role`; the API uses the
service-role Supabase client after independently checking the user's workspace access.

## Integration notes and limitations

- This service manages draft lifecycle and approval state; it does not itself publish
  content to social platforms.
- Moving a draft from `approved` to `scheduled` does not create a `schedules` row.
  Scheduling integration is a separate responsibility.
- The `publishing`, `published` and `failed` transitions are intended to be driven by
  trusted publishing workers or authorized lifecycle operations.
- Database-level transition behavior must be verified against the applied migration
  and Supabase database, in addition to the mocked Python API/service tests.


---

# Day 7: Approval expiry and missed-deadline recovery

## Components

| Piece | Location |
|---|---|
| Approval expiry worker | `backend/app/workers/approval_expiry.py` |
| Celery application and schedule | `backend/app/workers/celery_app.py` |
| Atomic expiry database function | `public.expire_overdue_approvals(integer)` |
| Deadline trigger | `public.set_approval_deadline()` |
| Database migration | `supabase/migrations/0013_missed_approval_detection.sql` |
| Notification fixture | `fixtures/platform/approval_expired_notification.json` |
| Worker tests | `backend/tests/test_approval_expiry.py` |

## Approval deadlines

New pending approval records receive a default deadline of 24 hours after insertion when `deadline_at` is NULL.

An explicitly supplied deadline is preserved.

The deadline trigger runs before INSERT. It does not automatically change deadlines on existing approval records.

## Expiry processing

The database function:

`public.expire_overdue_approvals(p_limit integer DEFAULT 100)`

is the authoritative expiry operation.

- Accepts a batch limit between 1 and 500.
- Selects pending approvals whose deadlines have passed.
- Locks the draft before locking the approval, matching the draft transition lock order.
- Rechecks the approval decision and deadline after obtaining locks.
- Expires only approvals whose draft is still `awaiting_approval`.
- Records `decided_at` and the comment `Approval deadline expired`.
- Creates an `approval_expired` notification for the original requester.
- Uses a stable deduplication key: `approval-expired:<approval_id>`.
- Is executable by `service_role`, not ordinary authenticated users.

The RPC returns newly inserted notification details:
`notification_id`, `workspace_id`, `user_id`, `draft_id`, `title`, `body`, and `actions`.

## Notification actions

The expiry notification offers two actions:

| Label | Target draft status |
|---|---|
| Reschedule | `rescheduled` |
| Discard | `discarded` |

These are action metadata, not automatic transitions. A user action must still go through the authorized draft transition API.

An expired approval never grants permission to publish a draft.

## Background worker

The Celery task is:

`app.workers.approval_expiry.check_overdue_approvals`

It runs every 300 seconds (5 minutes).

Each run:

1. Calls the expiry RPC with a batch size of 100.
2. Fetches up to 100 most recent `approval_expired` notifications.
3. Combines existing notifications with newly returned RPC notifications.
4. Looks up the requester's email address.
5. Sends or retries email through `send_notification_email`.
6. Counts sent, failed, and skipped email attempts.

The worker does not publish drafts or directly change draft statuses.

The email service uses `notification_deliveries` to prevent resending deliveries already marked `sent`. Pending and failed deliveries can be retried.

## Recovery and limitations

Fetching existing expiry notifications allows the worker to recover notifications created during an earlier run when that run did not complete email delivery.

The recovery query is bounded to the 100 most recent expiry notifications per run. Older notifications outside that batch may need a later run to be retried.

The expiry RPC skips approvals without a `requested_by` user. Such approvals remain pending and require data correction or a separate recovery process.

The current email idempotency implementation can still send a duplicate if the email provider accepts a request but the application records an ambiguous network failure and retries with a new idempotency key.
