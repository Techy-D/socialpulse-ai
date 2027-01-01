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
- Missing, private or deleted videos produce no metric row. Hidden or unsupported values are
  marked unavailable in `metric_snapshot`; legacy bigint columns retain `0` placeholders.
  Consumers must use `metric_snapshot` availability instead of treating those placeholders
  as measured zeroes. Comments are not synced.
- `recorded_at` is the job's `snapshot_at`, set once at dispatch and reused by every retry.
  Re-running a job rewrites the same rows. A later scheduled run adds a new snapshot.

## Canonical published-post eligibility

Monitoring and published-post analytics use canonical `posts` rows, never `schedules`.
A provider sync may set `posts.status` to `published` only when the adapter explicitly
verifies a public, processed post and returns a valid, non-future provider publication
timestamp. Missing or unknown provider state is not promoted. Upserts omit `status` for
unverified records, so an ingestion retry does not replace an existing status with an
unverified value.

The YouTube adapter verifies each playlist video with `videos.list` fields
`status.privacyStatus`, `status.uploadStatus`, `status.publishAt`, and
`snippet.publishedAt`. Only `public` plus `processed`, without a scheduled `publishAt`,
and with a valid timestamp is eligible. Private, unlisted, scheduled, missing, deleted,
unavailable, malformed, and unknown-state videos are excluded. The provider field
semantics are documented at [YouTube video status](https://developers.google.com/youtube/v3/docs/videos#status)
and [YouTube video snippet](https://developers.google.com/youtube/v3/docs/videos#snippet).

Instagram ingestion does not currently provide verified visibility semantics and does
not set `posts.status` to `published`. LinkedIn mock publication is not an external
provider publication and is not eligible. A previously stored `published` status is not
automatically downgraded when a later provider response is unknown; consumers requiring
current visibility must revalidate it or store a separately verified provider-state
field. Day 10 monitoring must require canonical published status, a provider ID, a valid
past timestamp, and workspace ownership through the social account.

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
  "url": "https://www.youtube.com/watch?v=AbCdEfGhIjK",
  "publication_status": "published",
  "visibility": "public",
  "publication_verified": true
}
```

Metrics (`fixtures/platform/youtube_metrics.normalized.json`), keyed by video id. The adapter
returns `null` for counts YouTube hides. The legacy scalar columns retain `0` placeholders
for compatibility, while `metric_snapshot` records those fields as unavailable; consumers
must not interpret the legacy placeholder as a measured zero.

```json
{
  "AbCdEfGhIjK": { "views": 1520, "likes": 87, "comments": 12 },
  "LmNoPqRsTuV": { "views": 340, "likes": null, "comments": null }
}
```

Stored mapping: `posts.platform_post_id` = video id, `posts.content` = title plus description,
`posts.post_type` = `video`, `posts.published_at` = verified `published_at`. The sync sets
`posts.status` to `published` only after current public/processed YouTube metadata has been
verified; otherwise it omits status so an upsert does not assign an unverified value.
`post_metrics` gets `views`, `likes`, `comments` and `recorded_at`
(`shares`, `reach`, `impressions` keep their legacy default `0`) plus `metric_snapshot`.
The JSON metadata is authoritative: `status` is `success` or `provider_error`, `values`
contains each numeric value or `null`, and `availability` marks every metric as `available`
or `unavailable`. A real zero is available. An absent `metric_snapshot` on an older row
means availability is unknown, not available. Provider failures are persisted as
`status=provider_error` with an allowlisted error code and unavailable metric values.

## Post-publication monitoring (Day 10)

The existing Celery Beat app registers exactly one `monitor-published-post-metrics` entry for
`app.workers.post_monitoring.monitor_published_posts`. Its cadence is configured with
`POST_MONITORING_INTERVAL_SECONDS` (default `3600`, minimum `60`, maximum `86400`). Beat
expires a queued delivery after one cadence so delayed work does not accumulate indefinitely.
The task enumerates account workspaces with stable keyset pagination, deduplicates workspace
IDs, and invokes `monitor_workspace_posts` once per workspace. Each nested result preserves
per-post statuses and the service summary. Provider, persistence, conflict, or stale-ownership
outcomes make the task return `partial_failure`; a workspace-level service exception is
reported with a sanitized `monitoring_failed` code.

The service selects `published` posts through accounts belonging to each workspace, then
rechecks each YouTube provider ID with targeted `videos.list` requests before fetching metrics.
Historical `posts.status` alone does not establish current visibility. Instagram and LinkedIn
mock records remain unsupported/ineligible and receive no snapshot writes.

`POST_MONITORING_INTERVAL_SECONDS` is a Beat cadence, not a provider retry interval. Existing
YouTube sync and approval-expiry Beat entries are unchanged. Run one Beat process. A renewable Redis lease on the broker prevents concurrent task
execution while the lease is healthy. Lease loss stops work between workspaces. An in-flight
workspace can continue during a Redis outage, so strict database fencing is not guaranteed.
Delivery expiry also limits stale queued work.

The service accepts one timezone-aware `snapshot_at` value per invocation. Reuse that exact
value when retrying. Migration 0029 defines the service-role-only
`persist_post_metric_snapshot` RPC. It locks the post and account, rechecks their workspace
relationship and published status, then inserts or compares the immutable snapshot in one
transaction. Identical replays return `persisted` with `identical_replay`; conflicting values
return `conflict` without changing the original. Stale ownership returns `skipped`.
Migration 0029 has not been applied or live-schema-verified. PostgreSQL locking and RPC
execution require disposable-database validation before deployment.

Example periodic task result:

```json
{
  "status": "partial_failure",
  "workspaces_seen": 1,
  "workspaces_succeeded": 0,
  "workspaces_partial_failure": 1,
  "workspaces_failed": 0,
  "results": [{
    "workspace_id": "<workspace-uuid>",
    "status": "partial_failure",
    "monitoring": {
      "snapshots_persisted": 1,
      "snapshots_failed": 1,
      "outcomes": [
        {"post_id": "<post-uuid>", "status": "persisted"},
        {"post_id": "<other-post-uuid>", "status": "failed", "reason": "database_error"}
      ]
    }
  }]
}
```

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

---

# Day 8: Publishing queue and schedule management

This section describes workspace-scoped publishing queue operations, including queue listing, rescheduling, and dropping scheduled posts.

## Components

| Piece | Location |
|---|---|
| Publishing queue API | `backend/app/api/v1/publishing_queue.py` |
| Queue service | `backend/app/services/publishing_queue.py` |
| API tests | `backend/tests/test_publishing_queue_api.py` |
| Service tests | `backend/tests/test_publishing_queue_service.py` |
| Database functions | `public.reschedule_schedule`, `public.drop_scheduled_post` |
| Database migration | `supabase/migrations/0015_reschedule_queue_operations.sql` |

The API uses the authenticated user's identity and checks workspace membership. Database operations use the backend service-role client. The service-role key must never be exposed to clients.

## Endpoints

Paths below are relative to `/api/v1`.

| Method | Path | Description |
|---|---|---|
| GET | `/workspaces/{workspace_id}/publishing-queue` | List workspace schedules with optional filters and pagination. |
| POST | `/workspaces/{workspace_id}/publishing-queue/{schedule_id}/reschedule` | Change the scheduled publication time. |
| POST | `/workspaces/{workspace_id}/publishing-queue/{schedule_id}/drop` | Discard a scheduled draft and remove its schedule rows. |

All endpoints require a bearer token and workspace membership.

## Queue listing

`GET /workspaces/{workspace_id}/publishing-queue`

Optional query parameters:

| Parameter | Description |
|---|---|
| `start_at` | Include schedules at or after this timestamp. |
| `end_at` | Include schedules at or before this timestamp. |
| `social_account_id` | Filter by connected social account. |
| `draft_status` | Filter by draft status. Allowed: `approved`, `scheduled`, `publishing`, `published`, `failed`. |
| `limit` | Number of results (1–100, default 50). |
| `offset` | Number of results to skip (default 0). |

Timestamps must include a timezone. When both `start_at` and `end_at` are supplied, the start must not be later than the end.

Results are ordered by `scheduled_at` and include the associated draft object.

Example response:

```json
{
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "items": [
    {
      "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
      "workspace_id": "11111111-1111-1111-1111-111111111111",
      "draft_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
      "social_account_id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
      "scheduled_at": "2026-12-20T10:00:00+00:00",
      "published_at": null,
      "attempts": 0,
      "draft": {
        "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        "status": "scheduled",
        "platform": "youtube",
        "content": "A sample scheduled post"
      }
    }
  ],
  "limit": 50,
  "offset": 0
}
```

The example is illustrative; optional database fields may be null.

## Reschedule a scheduled post

`POST /workspaces/{workspace_id}/publishing-queue/{schedule_id}/reschedule`

Request:

```json
{
  "scheduled_at": "2026-12-21T10:00:00Z"
}
```

The timestamp must be timezone-aware and in the future.

Successful response:

```json
{
  "schedule_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  "draft_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "previous_scheduled_at": "2026-12-20T10:00:00+00:00",
  "scheduled_at": "2026-12-21T10:00:00+00:00",
  "draft_status": "scheduled"
}
```

Rules:

- Only workspace owners and admins can reschedule.
- The draft must currently have status `scheduled`.
- Published schedules cannot be rescheduled.
- The new time must be in the future.
- The existing approval is preserved. Rescheduling does not create a new approval or reset its deadline.
- The database operation locks the draft and schedule and records `schedule.rescheduled` in `audit_logs`.

## Drop a scheduled post

`POST /workspaces/{workspace_id}/publishing-queue/{schedule_id}/drop`

Request:

```json
{
  "comment": "Campaign postponed"
}
```

The comment is optional and limited to 2,000 characters.

Successful response:

```json
{
  "draft_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "status": "discarded",
  "transition": {
    "draft_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    "from_status": "scheduled",
    "to_status": "discarded"
  }
}
```

The `transition` object contains the result returned by the existing `transition_draft_status` database function; its exact fields depend on that function's response.

Rules:

- Only an unpublished schedule whose draft is currently `scheduled` can be dropped.
- The existing lifecycle function enforces transition authorization and approval handling.
- The draft transitions to `discarded`.
- All schedule rows for that draft in the workspace are deleted.
- The lifecycle transition is audited through the existing draft audit mechanism.

Dropping removes schedule rows rather than retaining them as historical records. The draft transition and audit log provide the remaining record of the operation.

## Error responses

| HTTP status | Meaning |
|---|---|
| `401` | Missing or invalid authentication. |
| `403` | Not a workspace member or insufficient database permission. |
| `404` | Schedule or associated resource not found. |
| `409` | Invalid operation, published schedule, non-scheduled draft, or invalid scheduling state. |
| `422` | Invalid UUID, timestamp, query parameter, or request body. |
| `503` | Database or workspace verification service unavailable. |

Database error messages are not returned to API clients.

## Database permissions and atomicity

The migration installs:

- `public.reschedule_schedule(uuid, uuid, timestamptz, uuid)`
- `public.drop_scheduled_post(uuid, uuid, uuid, text)`

Both functions are `SECURITY DEFINER` with a restricted search path. Execution is revoked from `PUBLIC`, `anon`, and `authenticated`, and granted to `service_role`.

Rescheduling locks the associated draft and schedule, updates the scheduled time, and inserts an audit log entry in one transaction.

Dropping delegates the draft transition to `public.transition_draft_status`.

## Negative-sentiment alerts

### Evaluate workspace negative sentiment

`POST /api/v1/workspaces/{workspace_id}/alerts/negative-sentiment/evaluate`

Evaluates the latest available sentiment result for each feedback item in the
workspace. The endpoint requires workspace membership through
`require_workspace`.

Request body:

    {
      "threshold": 0.5,
      "min_sample_size": 3
    }

- `threshold`: Negative sentiment share required to trigger an alert. Range: 0 to 1. Default: `0.5`.
- `min_sample_size`: Minimum number of analyzed feedback items required. Minimum: `1`. Default: `3`.

An alert triggers when the analyzed sample meets the minimum size and the
negative sentiment share is greater than or equal to the configured threshold.
Only the latest sentiment result per feedback item is counted.

Example triggered response:

    {
      "workspace_id": "11111111-1111-4111-8111-111111111111",
      "alert_triggered": true,
      "negative_count": 8,
      "analyzed_count": 10,
      "negative_share": 0.8,
      "threshold": 0.5,
      "min_sample_size": 3,
      "notification_count": 2
    }

Example non-triggered response:

    {
      "workspace_id": "22222222-2222-4222-8222-222222222222",
      "alert_triggered": false,
      "negative_count": 2,
      "analyzed_count": 10,
      "negative_share": 0.2,
      "threshold": 0.5,
      "min_sample_size": 3,
      "notification_count": 0
    }

When triggered, a `negative_sentiment_alert` notification is created for each
workspace member. Notification deduplication uses the workspace, recipient,
UTC calendar day, threshold, and minimum sample size. Repeated evaluations
with the same key do not create duplicate notification rows.

The deduplication key is stored in `notifications.dedupe_key`, protected by a
partial unique index. The schema change is introduced by
`0023_negative_sentiment_alert_deduplication.sql`.

Engagement-drop alerts are not included in this implementation.


## Platform Security API

### GET /api/v1/workspaces/{workspace_id}/audit-logs

Returns audit events. Only workspace owners and admins can call it.

Query parameters:
- `limit`: integer, 1–100; default 50.
- `offset`: integer, 0 or greater; default 0.

Example request:

```http
GET /api/v1/workspaces/11111111-1111-4111-8111-111111111111/audit-logs?limit=20&offset=0
Authorization: Bearer <user_access_token>
```

Example response:

```json
{
  "items": [
    {
      "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      "workspace_id": "11111111-1111-4111-8111-111111111111",
      "actor_id": "33333333-3333-4333-8333-333333333333",
      "action": "draft.approved",
      "entity_type": "draft",
      "entity_id": "44444444-4444-4444-8444-444444444444",
      "details": {
        "from_status": "awaiting_approval",
        "to_status": "approved"
      },
      "created_at": "2026-12-18T10:00:00+00:00"
    }
  ],
  "limit": 20,
  "offset": 0,
  "has_more": false
}
```

Errors:
- `401`: missing or invalid authentication.
- `403`: not a member, or the role is `member` (`Insufficient workspace permissions`).
- `422`: invalid pagination parameters.
- `503`: workspace membership cannot be verified.

### YouTube connection

`POST /api/v1/workspaces/{workspace_id}/youtube/oauth/authorize` is limited to owners and admins. The callback checks the role again before exchanging the code.

```json
{"detail": "Insufficient workspace permissions"}
```

### Rate limiting

Two fixed 60-second windows per client IP: one per route (UUIDs and numbers in the path count as the same route) and one across all `/api/v1/` routes. Exceeding either returns 429 with `Retry-After`:

```json
{"detail": "Rate limit exceeded. Try again later."}
```

Configuration:
- `RATE_LIMIT_REQUESTS_PER_MINUTE`: per route; default 120; 1 to 10000.
- `RATE_LIMIT_IP_REQUESTS_PER_MINUTE`: across routes; default 600; 1 to 100000.
The limiter is process-local and does not provide a shared quota across multiple workers. Behind a proxy, start uvicorn with `--proxy-headers --forwarded-allow-ips=<proxy IP>`.

### Log redaction

Bearer tokens, JWTs, common API key formats, configured secrets, OAuth `code`/`state` query values and connection-URL passwords are replaced with `[REDACTED]` in messages, arguments, `extra` fields and tracebacks, for the API and Celery. It is pattern-based: a secret in an unknown format would not be caught.

# Day 9: Scheduled publication worker

This section documents the dormant, manually invoked scheduled publishing worker. It complements the Day 8 publishing queue APIs; it does not add an endpoint or recurring schedule.

## Components and lifecycle

| Component | Location |
|---|---|
| Explicit publish and retry tasks | backend/app/workers/publishing.py |
| Schedule state reads and RPC calls | backend/app/services/scheduled_publishing.py |
| Celery task module registration | backend/app/workers/celery_app.py |
| Atomic lease and lifecycle RPCs | supabase/migrations/0026_scheduled_publishing.sql |
| Focused mocked worker tests | backend/tests/test_scheduled_publishing_worker.py |

The worker lifecycle is:

    approved → scheduled → publishing → published
                                  └──────→ failed
    failed → scheduled (only after an eligible, manually invoked retry)

The claim RPC locks the draft and then its schedule. It verifies that the schedule is due, the retry time has arrived, the draft is scheduled, an approved decision exists, no lease fields remain, and the SQL attempt ceiling has not been reached. It assigns a fresh UUID lease token, sets a five-minute expiry, increments attempts, and transitions the draft to publishing through transition_draft_status.

The finish RPC uses the same lock order and requires the draft to remain publishing, the exact lease token, and a lease expiry later than the current time. Success requires a non-empty provider post ID and URL. It stores those values and published_at on schedules, clears retry/lease/error fields, and transitions to published. A failure stores a short sanitized error code and transitions to failed.

## Supported publishing capability

LinkedIn is mock-only. The publish task explicitly constructs LinkedInMockAdapter. The adapter returns simulated results; its returned ID and the worker-created LinkedIn-style URL are not evidence of an externally published post.

YouTube and Instagram live publishing are unsupported. The worker rejects a non-LinkedIn platform before constructing an adapter. It does not fall back from a live adapter to a mock adapter.

## Manual task entry points

The API process does not invoke these tasks. No publishing dispatcher, polling loop, Celery Beat entry, or other automatic publishing trigger is configured.

An operator can explicitly invoke one persisted schedule:

    celery -A app.workers.celery_app:celery_app call app.workers.publishing.publish_schedule --args='["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"]'

A retry invocation accepts only the persisted schedule ID. The worker reads the retained retry fence from that schedule; callers do not provide a token:

    celery -A app.workers.celery_app:celery_app call app.workers.publishing.retry_failed_schedule --args='["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"]'

When eligible, the retry task calls retry_failed_publication. That RPC verifies the failed draft, approval, retry due time, attempt limit and retained token, then consumes the token and changes failed to scheduled atomically. Only after that succeeds does the task run the normal claim-and-publish path, which creates a fresh lease token.

Retry task prechecks return retry_not_due, retry_exhausted, or retry_unavailable for missing/invalid state. The database RPC remains authoritative if state changes after the read. SQLSTATE results are sanitized: 40001 maps to retry_conflict, P0001 to approval_rejected, P0002 to schedule_missing, and other or missing codes to database_error. Raw database messages and details are not included.

After the retry RPC returns `status=scheduled`, `execute_retry()` reports one of these worker-helper outcomes:

- `retry_published`: the normal publication path acquired a fresh claim and returned `status=published`. Publication is confirmed by the worker result.
- `retry_scheduled_not_claimed`: the retry transition succeeded, but the subsequent claim returned no schedule. Publication is not confirmed; an operator may invoke `publish_schedule` again to attempt a claim. No automatic retry is started.
- `retry_publication_failed`: the retry transition succeeded, but the subsequent publication path did not return `status=published`. The result includes only an allowlisted `publication_status` and, when available, a sanitized `error_code`. For `publication_status=persistence_pending`, the mock provider returned success but local persistence failed, so the final persisted result is uncertain and requires reconciliation.

These are `execute_retry()` helper outcomes after a successful retry transition. They are separate from the underlying `retry_failed_publication` RPC result (`status=scheduled`) and from its sanitized error outcomes.

## Attempt counting and retry policy

The schedules.attempts value counts total claims, including the initial attempt. YOUTUBE_SYNC_MAX_RETRIES is currently reused as the worker retry budget; its default is 5 and its allowed maximum is 20. The worker calculates the total-attempt budget as configured retries plus one. Retry delays use bounded exponential backoff with jitter. Only AdapterRateLimitError is retried by this worker; other handled adapter failures and unsupported platforms are terminal.

The SQL RPC accepts a bounded p_max_attempts value from 1 through 21 and caps the database-wide total at 21 claims. The RPC default is 6, matching the default five retries plus the initial attempt. The worker passes its configured total explicitly. An eligible retry must be invoked manually after next_attempt_at. There is no automatic retry dispatch.

## Representative outcomes

A successful mock publication returns this worker result:

    {"status":"published","provider_post_id":"mock-linkedin-published"}

The finish RPC persists provider_post_id, published_url, published_at and a cleared last_error on the schedule. The example fixture separates the worker result from persisted schedule fields.

A retryable rate-limit failure returns a worker result such as:

    {"status":"retry_scheduled","delay_seconds":45.0}

The finish RPC records failed status, last_error=rate_limited, and a future next_attempt_at while retaining the retry fence with a NULL lease expiry. The token is intentionally omitted from examples and task results.

When the configured attempt budget is exhausted, the worker returns:

    {"status":"failed","error_code":"retry_exhausted"}

The terminal finish clears the lease and retry time. It does not make the schedule claimable again.

## Ambiguous persistence and deployment limits

If mock publication succeeds but result persistence fails, the worker returns persistence_pending with the provider ID and logs only a generic warning. It does not immediately publish again. The schedule may remain publishing with lease state; even an expired lease is not automatically reclaimed because the provider result is ambiguous. Reconciliation is required before another attempt.


These fixtures and tests are representative source-level examples. Migration 0026 has not been applied or integration-tested against PostgreSQL as part of this documentation update. Database lock/concurrency behavior and real provider behavior remain unverified. There is no live provider integration for the mock-only LinkedIn path.

## Post metric history and comparisons

Authenticated workspace members can read metrics for posts owned through a social account in
that workspace. A missing post and a post in another workspace both return 404. Missing or
invalid authentication returns 401, non-members receive 403, and an unavailable membership
service returns 503.

`GET /api/v1/workspaces/{workspace_id}/posts/{post_id}/metrics/history` returns snapshots
in ascending `recorded_at` order. `limit` defaults to 50 and accepts 1–100. Optional `start`
and `end` are inclusive timezone-aware timestamps. Pass `next_after` as `after` to fetch the
next page. The cursor is exclusive. A null cursor means there are no more rows in that range.

```json
{
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "post_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  "snapshots": [{
    "recorded_at": "2026-01-02T00:00:00Z",
    "status": "success",
    "values": {"views": 0, "likes": null, "comments": null, "shares": null, "reach": null, "impressions": null},
    "availability": {"views": "available", "likes": "unavailable", "comments": "unavailable", "shares": "unavailable", "reach": "unavailable", "impressions": "unavailable"}
  }],
  "next_after": null
}
```

`GET /api/v1/workspaces/{workspace_id}/posts/{post_id}/metrics/comparison` compares the
latest snapshot with `against=baseline` (default) or `against=previous`. For `previous`,
`previous_at` optionally selects an exact earlier timestamp. Without it, the immediately
preceding snapshot is used. Invalid timestamps, ranges, limits and comparison modes return 422.

The baseline uses the existing account, platform, format, topic and time-bucket grouping.
Posts have no verified topic field here, so topic is unknown. The target is excluded. The
latest peer snapshot at or before the target snapshot is used, with at least three measured
peer values required per metric. Group time buckets use the stored publication timestamp.
Missing history or insufficient peers produce unavailable comparisons.

```json
{
  "status": "ok",
  "current": 30,
  "reference": 20,
  "change": 10,
  "percent_change": 50
}
```

The example is one entry in the response's `metrics` object. Changes require available values
on both sides. A zero reference permits an absolute change and yields a null percentage.
Provider errors retain `status=provider_error`, and historical rows without metadata have
`status=unknown` and null values. Raw provider error details are never returned.

These reads use PostgREST relationship filters through the post and social account. The
relationships and migration 0029 must be present in the deployed schema. Baselines are
computed on demand using the latest eligible embedded snapshot per peer, with one query per
post page. Reads across multiple requests do not form a database snapshot, so concurrent
changes can affect pagination or comparisons.
