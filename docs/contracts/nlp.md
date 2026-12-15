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

## Day 7 — Trend Collectors

### Purpose

Collect keyword trend information from Google Trends and public YouTube search results. Each collection records its source, query, check timestamp, status, cache information, and returned data.

### Python module

`backend/app/nlp/trend_collectors.py`

### Functions

#### Google Trends

```python
collector = TrendCollector()

result = collector.collect_google_trends(
    "artificial intelligence",
    geo="IN",
    timeframe="now 7-d",
)
```

Collects Google search interest over time using `pytrends`.

#### YouTube Search

```python
collector = TrendCollector(youtube_api_key="YOUR_API_KEY")

result = collector.collect_youtube_search(
    "artificial intelligence",
    region="IN",
    limit=10,
)
```

Uses the YouTube Data API search endpoint to retrieve public video search results ordered by view count.

Note: This is YouTube search discovery, not an official YouTube Trending feed.

### Response format

```json
{
  "source": "google_trends",
  "query": "artificial intelligence",
  "checked_at": "2026-12-14T10:00:00+00:00",
  "status": "checked",
  "fallback_used": false,
  "cache_hit": false,
  "data": [
    {
      "timestamp": "2026-12-14T00:00:00+00:00",
      "interest": 81
    }
  ]
}
```

### Status and fallback behaviour

- `checked`: The live provider returned a valid list.
- `failed`: The live provider failed or the YouTube API key is unavailable.
- `fallback_used`: Indicates whether seeded data was returned after a failure.
- `cache_hit`: Indicates whether the result came from the in-memory TTL cache.
- `checked_at`: UTC timestamp of the collection attempt.

Failed results are not cached. Successful results are cached for 900 seconds by default.

### Configuration

- Google Trends dependency: `pytrends`
- YouTube API key: `YOUTUBE_API_KEY`
- YouTube API key is optional; without it, YouTube collection reports a failed status and can return seeded fallback data.

### Testing

Run the focused tests:

```powershell
$env:PYTHONPATH="backend"
pytest backend/tests/test_trend_collectors.py -q
```

Sample outputs are stored in:

`fixtures/nlp/trend_collectors_sample.json`

### Known limitations

- Google Trends availability depends on the upstream service.
- YouTube search results are not an official trending ranking.
- The cache is in-memory and is not shared between application workers.
- Seeded fallback data is supplied by the caller.
## Day 7 — Trend Persistence

Python module: `backend/app/nlp/trend_persistence.py`

### Function

`persist_trend_status(client, *, workspace_id, collection, region="IN")`

Persists one keyword-level collection status record to the Supabase `trends` table.

The function requires:
- An injected Supabase client.
- An explicit, non-empty workspace ID.
- A collection containing `source`, `query`, `checked_at` and `status`.
- A status of `checked` or `failed`.

### Database field mapping

| Collection field | Database field |
|---|---|
| `query` | `keyword` |
| `source` | `source` |
| `status` | `source_status` |
| `checked_at` | `checked_at` |
| `region` argument | `region` |
| `workspace_id` argument | `workspace_id` |

The function uses an insert, not an upsert. The current trends table does not define a natural unique key for collection observations.

The return value is the number of rows reported in the Supabase response.

### Persistence scope and limitations

- This function persists keyword-level collection status only.
- Google Trends historical observations remain in collector output; their individual observation timestamps are not stored in the current trends schema.
- YouTube video metadata remains in collector output and is not converted into numeric `trend_value`.
- The `momentum` field is not populated by this function.
- The workspace ID in sample fixtures is illustrative only.
- Persistence tests use a mocked Supabase client. They do not perform live database writes.
- Live persistence requires project-lead approval and an approved workspace. Do not use the illustrative fixture workspace ID for writes.

### References

- Persistence fixture: `fixtures/nlp/trend_persistence_sample.json`
- Persistence tests: `backend/tests/test_trend_persistence.py`

### Test command

```powershell
$env:PYTHONPATH="backend"
pytest backend/tests/test_trend_persistence.py -q
```
