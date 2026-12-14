# SocialPulse AI - NLP and Platform Adapters Contract

## Purpose

The platform adapter layer provides a common interface for retrieving social
media posts, metrics and comments from different platforms.

It supports:
- Platform-independent asynchronous adapter methods.
- Seeded mock adapters for Instagram, LinkedIn and YouTube.
- A read-only real Instagram Graph API adapter.
- A real YouTube adapter.
- Shared response normalization.
- Capability and source-status tracking.

## Common Adapter Interface

Location: `backend/app/adapters/base.py`

Abstract class: `PlatformAdapter`

Methods:
- `fetch_posts(access_token, limit, cursor, since)`
- `fetch_metrics(access_token, post_ids)`
- `fetch_comments(access_token, post_id, limit, cursor)`
- `publish(access_token, content)`

All methods are asynchronous. The access token is supplied by the caller
for each operation and is not stored by the adapter.

Individual platforms may explicitly reject unsupported operations.

## Real Instagram Adapter

Location: `backend/app/adapters/instagram.py`

Class: `InstagramAdapter`

The adapter uses the Meta Graph API with the Unified Login flow.

API base:
`https://graph.facebook.com/v27.0`

Constructor:
- `instagram_user_id`: Instagram professional account ID.
- `transport`: Optional HTTP transport for testing.
- `api_base`: Optional API base URL.

Supported operations:

### fetch_posts()

- Retrieves media for the configured Instagram account.
- Requests ID, caption, media type, media URL, permalink, timestamp
  and username.
- Supports limits, pagination cursors and a `since` filter.
- Returns normalized post mappings.

### fetch_comments()

- Retrieves comments for a specified media ID.
- Supports limits and pagination cursors.
- Maps comment text, author, timestamp and likes.

Unsupported operations:

### fetch_metrics()

Raises `UnsupportedOperationError`. Instagram Insights permissions
and metric availability are not enabled or verified in this adapter.

### publish()

Raises `UnsupportedOperationError`. Publishing is not implemented.

### Error handling

Authentication, permission, rate-limit, network and general API failures
are mapped to the shared adapter error types.

Access tokens are not logged or stored by the adapter.

### Verification status

The Instagram account token and assigned account were verified separately
against the live Meta Graph API.

The verified account had zero published media. Therefore, live post retrieval
returned an empty list. Automated adapter tests use mocked HTTP responses;
they do not claim to demonstrate live post retrieval.

## Mock Platform Adapters

Location: `backend/app/adapters/mock/`

Implemented adapters:
- `InstagramMockAdapter`
- `LinkedInMockAdapter`
- `YouTubeMockAdapter`

Shared implementation:
- `MockPlatformAdapter` in `mock/base.py`

Mock adapters use generated SocialPulse demo tables:
- `social_accounts`
- `posts`
- `post_metrics`
- `feedback`
- `sentiment_results`

They support platform-specific post retrieval, filtering, pagination,
metrics, comments and simulated publishing.

Mock publishing does not publish to a real social media account.

## Real YouTube Adapter

Location: `backend/app/adapters/youtube.py`

The YouTube adapter uses the YouTube Data API for real platform data.
Its implementation is covered by `backend/tests/test_youtube_adapter.py`.

A separate `YouTubeMockAdapter` supports local demo data.

## Shared Response Normalization

Location: `backend/app/adapters/normalization.py`

Functions:

### normalize_post(post)

- Converts platform identifiers to lowercase.
- Provides a common `content` field.
- Uses the YouTube title when content is unavailable.
- Provides `published_at` when the source does not supply it.
- Preserves platform-specific fields.

### normalize_metrics(post_id, metrics)

Provides:
- `post_id`
- `views`
- `likes`
- `comments`
- `shares`
- `reach`
- `impressions`

Unavailable metric values are represented by `None`.

### normalize_comment(comment)

Provides:
- `text`
- `content`
- `author_name`
- `published_at`
- `sentiment`

Additional source-specific fields are preserved.

### NormalizedPlatformAdapter

Location: `backend/app/adapters/normalized.py`

Wraps an existing adapter and normalizes its read responses.
Publishing is delegated to the underlying adapter.

## Capability Registry

Location: `backend/app/adapters/registry.py`

Class: `CapabilityRegistry`

Tracks registered adapters, declared capabilities and source status.

Default capabilities:
- `posts`
- `metrics`
- `comments`

Functions:
- `register(adapter, capabilities)`
- `record_success(platform)`
- `record_failure(platform, error)`
- `get_status(platform)`
- `snapshot()`
- `get_adapter(platform)`

Registration initializes status as `unknown`. The registry does not
automatically perform a live health check or register adapters at startup.
The application caller is responsible for registration and status updates.

## Normalized Data Fields

### Post
- `id`
- `platform`
- `content`
- `published_at`

### Metrics
- `post_id`
- `views`
- `likes`
- `comments`
- `shares`
- `reach`
- `impressions`

### Comment
- `text`
- `content`
- `author_name`
- `published_at`
- `sentiment`

Platform-specific fields are preserved where available.

## Sample Outputs

Location: `fixtures/nlp/`

- `instagram_adapter_sample.json`
- `linkedin_adapter_sample.json`

These fixtures contain seeded demo data. They are not live API responses.

## Tests

Relevant test files:
- `backend/tests/test_platform_adapter.py`
- `backend/tests/test_instagram_adapter.py`
- `backend/tests/test_youtube_adapter.py`
- `backend/tests/test_sds_day3_adapters.py`
- `backend/tests/test_adapter_normalization.py`

The tests cover adapter behavior, pagination, metrics, comments,
simulated publishing, normalization, registry status, Instagram API
response handling and error mapping.

## Current Scope and Limitations

- Instagram has a seeded mock adapter and a real read-only Graph API adapter.
- LinkedIn currently uses seeded local demo data.
- YouTube has a real adapter and a separate mock adapter.
- Instagram metrics and publishing are not implemented.
- Live Instagram post retrieval has not yet been demonstrated with
  published content on the verified account.
- Mock publishing only simulates a successful response.
- The registry tracks explicitly recorded status; it does not independently
  verify external platform availability.
- Real LinkedIn API integration remains future work.
