# SocialPulse AI - NLP and Platform Adapters Contract

## Day 5 — Feedback Intent Classification

Intent is a separate prediction from sentiment. The classifier does not accept sentiment labels or scores, and this workflow never updates `sentiment_results`.

The taxonomy is exactly `question`, `complaint`, `suggestion`, `purchase_intent`, `praise`, and `neutral`. A `question` includes direct or indirect requests for information (such as asking to learn more); general curiosity alone is not `purchase_intent`, which requires a clear desire or plan to buy/order or a question about where/how to purchase. `complaint` reports a problem or dissatisfaction, `suggestion` proposes a change, `praise` primarily compliments an experience, and `neutral` is an acknowledgment or statement without a clearer intent. `backend/app/nlp/feedback_intent_classifier.py` applies deterministic language rules first, using precedence complaint → purchase intent → suggestion → question → praise → neutral. Materially conflicting or unclear cases use the shared LLM gateway and the versioned `feedback_intent_classification` prompt. Comment text is untrusted input. A structured response is either `{"status":"classified","intent_label":"<allowed label>"}` or `{"status":"abstain","intent_label":null}`. Invalid combinations are unresolved; abstention is never stored as a label.

Supported metadata languages are `en`, `hi`, and `mr`, normalized with the existing model registry. Missing or unsupported language, malformed model output, provider failures, and LLM abstentions stay unresolved; the classifier never guesses a label. Outcomes expose label, language, method (`rule`, `llm`, or `unresolved`), model identifier, and failure reason.

Migration `supabase/migrations/0016_feedback_intent_results.sql` creates `public.feedback_intent_results`, uniquely keyed by `feedback_id`. Authenticated users get read-only member access through the related feedback row. This workflow does not share or alter the sentiment result table.

`FeedbackIntentRepository` uses ordered keyset pages with captured upper feedback ID and `collected_at` bounds; pages advance after the last returned ID. Workspace filtering is applied to selected feedback. `FeedbackIntentService` classifies missing intent rows in batches of at most 100, upserts by `feedback_id`, then reads results back. Completion requires exactly one intent and at least one sentiment result for each selected feedback. Existing intent rows are skipped. Duplicate sentiment rows are reported and left untouched. Missing results, duplicate intents, orphan references, unsupported language, abstentions, and unresolved classification/persistence failures make the run incomplete. Workspace selections use the full feedback inventory to distinguish true orphans from records in another workspace.

The cursors are not a transaction snapshot. Feedback deleted before its page is read may be absent; edits to existing rows may be observed during a run. New rows using the normal `collected_at` default after the captured time bound are excluded. A late-committing transaction or deliberately backdated `collected_at` can still appear if its UUID and timestamp satisfy the bounds; strict snapshot isolation requires database-side snapshot support.

Operator command (not run automatically):

```powershell
$env:PYTHONPATH="backend"
# A bounded pilot verifies at most 10 rows, not the full selected dataset.
python scripts/backfill_feedback_intent.py --all-workspaces --limit 10 --provider ollama
python scripts/backfill_feedback_intent.py --workspace-id 00000000-0000-0000-0000-000000000001 --page-size 500 --batch-size 100
# Or explicitly authorize the global backfill:
python scripts/backfill_feedback_intent.py --all-workspaces --page-size 500 --batch-size 100 --provider ollama
```

Exactly one of `--workspace-id <uuid>` or `--all-workspaces` is required; neither is the default. `--limit` caps total selected feedback across all pages and must be a positive integer. With a limit, the command reports pilot-scope completion separately and explicitly marks full-dataset completion as unverified; its exit code reflects whether the selected pilot passed read-back and integrity checks. Without a limit, completion covers the full selected workspace scope. Invalid or conflicting scope arguments fail before application dependencies or database reads load. Batch size is limited to 100 to match repository writes. Local Ollama runs default to one concurrent classification, a 600-second request timeout, and one retry for transient connection or server errors; use `--concurrency`, `--request-timeout`, and `--provider-retries` to adjust these settings. Timeouts are not retried. The command reports unresolved IDs and exits nonzero unless the verified scope is complete. Tests inject fake repositories and generators; they do not call live Supabase or LLM services.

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

## Day 9 — Trend Sentiment and Risk Flags

### Purpose

Summarize audience sentiment for one trend keyword from its normalized posts and comments, and attach an explainable risk flag. The function reuses seeded sentiment predictions where valid and otherwise delegates to the existing `SentimentInferenceEngine`. It makes no live API calls and no database writes.

### Python module

`backend/app/nlp/trend_sentiment.py`

### Function

```python
analyze_trend_sentiment(
    keyword: str,
    posts: Sequence[Mapping[str, Any]] | None = None,
    comments: Sequence[Mapping[str, Any]] | None = None,
    *,
    engine: SentimentInferenceEngine | None = None,
    default_language: str | None = None,
    min_confidence: float = 0.55,
) -> TrendSentimentResult
```

```python
result = analyze_trend_sentiment(
    "Bus Pass Price Revision",
    posts,
    comments,
    default_language="en",
)
```

| Parameter | Default | Description |
|---|---|---|
| `keyword` | required | Trend keyword. Must be a non-empty string; returned stripped. |
| `posts` | `None` | Normalized posts. `None` is treated as empty. |
| `comments` | `None` | Normalized comments. `None` is treated as empty. |
| `engine` | `None` | Inference engine to use. If omitted and inference is needed, a default `SentimentInferenceEngine` is created lazily. No model is loaded when every item is seeded or skipped. |
| `default_language` | `None` | Language used when an item and its parent post declare none. Must be `en`, `hi` or `mr` if provided. |
| `min_confidence` | `0.55` | Predictions with a score below this value are `low_confidence`. Must be between 0 and 1 inclusive. |

The function raises `ValueError` for an empty or non-string `keyword`, a `min_confidence` outside 0–1, or an unsupported `default_language`. Bad items, invalid predictions and inference failures never raise; they are skipped and counted.

### Input items

Items are normalized post and comment mappings (or objects exposing the same attributes).

| Item | Analyzed text | Other fields used |
|---|---|---|
| Post | `content`, falling back to `title` | `id`, `language`, seeded sentiment |
| Comment | `text`, falling back to `content` | `post_id`, `language`, seeded sentiment |

Text is normalized with `normalize_text`. A missing, non-string or blank value is unusable and the next fallback field is tried.

### Seeded sentiment format

A seeded prediction may be placed directly on the item or in a nested `sentiment` mapping:

```json
{
  "id": "c1",
  "post_id": "p1",
  "text": "Smooth ride and on time.",
  "language": "en",
  "sentiment": {
    "sentiment_label": "positive",
    "sentiment_score": 0.95,
    "language": "en"
  }
}
```

A seeded prediction is valid when `sentiment_label` is `negative`, `neutral` or `positive` (case and surrounding whitespace ignored) and `sentiment_score` is a finite number from 0 to 1 (booleans are rejected).

- A valid seeded prediction on an item with usable text is reused without calling the engine, and needs no language.
- It is not reused when the item's own `language` differs from the seeded `language`; the item is sent to inference instead.
- An invalid seeded prediction is ignored and the item is sent to inference.
- A seeded prediction on an item with no usable text is not reused or counted; the item is skipped as `missing_text`.

### Supported languages and language resolution

Supported languages are `en`, `hi` and `mr`, matched without regard to case or surrounding whitespace through the model registry. No language detection is performed.

Language is resolved in this order:

1. The item's own `language`.
2. The seeded sentiment's `language`.
3. For comments, the parent post's declared language, matched by comment `post_id` and post `id`. This applies even when the parent post has no usable text. An unsupported parent language is not inherited.
4. `default_language`.

A declared language that is not supported rejects the item as `unsupported_language`; the default is not used as a substitute.

### Inference and confidence

Items without a reusable seeded prediction are grouped by language and sent to `SentimentInferenceEngine.predict`, one call per language. Each result is validated with the same label and score rules as seeded predictions. Invalid results are skipped as `invalid_prediction`. If a language group raises an error or returns the wrong number of results, all items in that group are skipped as `inference_failed` and other languages continue.

A prediction whose score is below `min_confidence` (default `0.55`; a score equal to the threshold is confident) is counted as `low_confidence`. This applies to seeded and inferred predictions. Low-confidence predictions are not counted as positive, negative, neutral or mixed.

### Response format

| Field | Description |
|---|---|
| `keyword` | Stripped keyword. |
| `total_items` | Number of posts plus comments supplied. |
| `analyzed_count` | Items with a validated prediction. |
| `skipped` | Count of skipped items by reason. Empty when none. |
| `reused_seeded_count` | Analyzed items that used a seeded prediction. |
| `inferred_count` | Analyzed items predicted by the engine. |
| `distribution` | Overall counts and proportions. |
| `mixed` | Trend-level mixed-reaction summary. |
| `by_source` | The same distribution shape for `post` and `comment`. |
| `risk` | Risk level, score and reasons. |

`total_items` always equals `analyzed_count` plus the sum of `skipped`.

`distribution` and each `by_source` entry contain `positive`, `negative`, `neutral` and `low_confidence`, each as `{"count", "proportion"}`:

- Counts sum to the analyzed count for that scope (overall, posts or comments).
- Proportions use that scope's analyzed count as the denominator, have four decimal places, and are adjusted so they sum to exactly 1.0. When nothing was analyzed, all proportions are 0.0.

### Mixed reactions

`mixed` is `{"is_mixed", "count", "proportion"}` and is separate from `distribution`.

Reactions are mixed when positive and negative reactions are each at least 25% of confident predictions (positive, negative and neutral; `low_confidence` is excluded). When mixed, `count` is the number of positive plus negative reactions and `proportion` is `count` divided by `analyzed_count`. Otherwise `is_mixed` is `false`, `count` is `0` and `proportion` is `0.0`.

### Risk flag

`risk` is `{"level", "score", "reasons"}`. Level is `low`, `medium`, `high` or `insufficient_data`.

Fewer than 5 confident predictions give `insufficient_data` with score 0 and one reason. Otherwise the score is the sum of these signals, with shares calculated over confident predictions:

| Signal | Points | Condition |
|---|---|---|
| Divided | +2 | `mixed.is_mixed` is true. |
| Backlash | +2 | At least 3 confident posts and 3 confident comments; at least 50% of comments are negative and at most 25% of posts are negative. |
| Negative-dominant | +1 | At least 50% of confident predictions are negative. |

Level is `high` for a score of 3 or more, `medium` for 2, and `low` for 0 or 1. Negative sentiment alone scores at most 1, so it is never treated as controversy or risk by itself.

Low-confidence handling: when at least 40% of analyzed predictions are `low_confidence`, a reason is added. When at least 50% are and the level is `high`, the level is lowered to `medium` and a reason is added; the score is unchanged.

Reason formats:

- `Divided: {pos} positive vs {neg} negative reactions.`
- `Backlash pattern: {comment_neg} of comments negative vs {post_neg} of posts.`
- `Negative-dominant ({neg}, avg confidence {avg}); not risky without division or backlash.`
- `{low} of predictions are low-confidence.`
- `Level capped at medium due to low prediction confidence.`
- `No division, backlash, or dominant negativity detected.`
- `Only {n} confident prediction(s) out of {total} analyzed; need 5.`

Percentages are rounded to whole numbers and the average confidence to two decimal places.

### Skipped items

| Reason | Cause |
|---|---|
| `unsupported_language` | The item's own or seeded language is not `en`, `hi` or `mr`. |
| `missing_text` | No usable text, including items that carry a seeded prediction. |
| `missing_language` | No seeded prediction to reuse and no language from the item, its parent post or `default_language`. |
| `invalid_prediction` | The engine returned an invalid label or score. |
| `inference_failed` | The engine failed, or returned the wrong number of results, for that language group. |

Empty or `None` inputs are valid: the result has zero counts, zero proportions, `mixed.is_mixed` of `false` and an `insufficient_data` risk level.

### Example response

```json
{
  "keyword": "Bus Pass Price Revision",
  "total_items": 11,
  "analyzed_count": 10,
  "skipped": {
    "missing_text": 1
  },
  "reused_seeded_count": 10,
  "inferred_count": 0,
  "distribution": {
    "positive": {"count": 5, "proportion": 0.5},
    "negative": {"count": 4, "proportion": 0.4},
    "neutral": {"count": 1, "proportion": 0.1},
    "low_confidence": {"count": 0, "proportion": 0.0}
  },
  "mixed": {
    "is_mixed": true,
    "count": 9,
    "proportion": 0.9
  },
  "by_source": {
    "post": {
      "positive": {"count": 4, "proportion": 0.8},
      "negative": {"count": 0, "proportion": 0.0},
      "neutral": {"count": 1, "proportion": 0.2},
      "low_confidence": {"count": 0, "proportion": 0.0}
    },
    "comment": {
      "positive": {"count": 1, "proportion": 0.2},
      "negative": {"count": 4, "proportion": 0.8},
      "neutral": {"count": 0, "proportion": 0.0},
      "low_confidence": {"count": 0, "proportion": 0.0}
    }
  },
  "risk": {
    "level": "high",
    "score": 4,
    "reasons": [
      "Divided: 50% positive vs 40% negative reactions.",
      "Backlash pattern: 80% of comments negative vs 0% of posts."
    ]
  }
}
```

### Fixtures

- `fixtures/nlp/trend_sentiment_inputs.json`: Sample input scenarios, keyed by case name. Each case has a `keyword`, `posts` and `comments`, with seeded sentiment predictions so no inference engine is needed. The `description` field is explanatory only and is not a function input.
- `fixtures/nlp/trend_sentiment_expected.json`: The expected sentiment and risk output for each scenario, using the same case names and the response format above.

The fixtures contain illustrative demo data. They are not live API responses.

### Known limitations

- Only the top predicted label and its score are available, so low confidence does not show which classes were close.
- Every analyzed item has equal weight; engagement metrics such as likes or reach are not used.
- Thresholds (confidence, minimum sample size, mixed, backlash and negative-dominance shares, low-confidence warning and cap) are module-level constants, not request parameters.
- Results are returned to the caller only; nothing is persisted.
## Day 8 — Trend Time-Series Classification

### Purpose

Classify Google Trends interest-over-time observations into one of five outcomes:

- `emerging`
- `growing`
- `stable`
- `declining`
- `insufficient_data`

The classifier is a deterministic computation layer. It does not collect external data, persist records, or modify the Supabase database.

### Python modules

| Module | Responsibility |
|---|---|
| `backend/app/nlp/trend_models.py` | Typed observation, indicator, and classification models |
| `backend/app/nlp/trend_analysis.py` | Timestamp validation, normalization, sorting, duplicate resolution, and indicator calculations |
| `backend/app/nlp/trend_rules.py` | Momentum thresholds and classification decisions |
| `backend/app/nlp/trend_classifier.py` | Public classifier interface and collection-response orchestration |

### Public interface

```python
from app.nlp.trend_classifier import classify_trend

result = classify_trend(collection)

payload = result.to_dict()
```

The function accepts a collector response mapping with:

- `source`
- `query`
- `status`
- `fallback_used`
- `cache_hit`
- `data`

The `data` field must contain timestamped Google Trends observations:

```json
[
  {
    "timestamp": "2026-01-01T00:00:00+00:00",
    "interest": 25
  },
  {
    "timestamp": "2026-01-08T00:00:00+00:00",
    "interest": 40
  }
]
```

Only Google Trends time-series observations are supported. YouTube video search metadata is not a normalized time series and must not be passed as trend observations.

### Validation and normalization

The analysis layer:

- Requires timezone-aware ISO-8601 timestamps.
- Normalizes timestamps to UTC.
- Requires numeric interest values in the inclusive range 0–100.
- Rejects boolean, non-numeric, non-finite, and out-of-range interest values.
- Sorts observations chronologically.
- Resolves duplicate timestamps by retaining the last occurrence in input order.
- Emits warnings for duplicate timestamps and irregular observation intervals.

Invalid observation series are not classified.

### Indicator calculations

Minimum observations: `4`.

The analysis calculates:

| Indicator | Meaning |
|---|---|
| `observation_count` | Number of unique observations |
| `first_timestamp` | Earliest normalized timestamp |
| `last_timestamp` | Latest normalized timestamp |
| `early_average` | Average interest in the initial comparison window |
| `recent_average` | Average interest in the recent comparison window |
| `absolute_change` | Recent average minus early average |
| `percentage_change` | Relative change against the early average |
| `volatility` | Population standard deviation of all observations |
| `direction` | `up`, `down`, `flat`, or `unknown` |
| `baseline_zero` | Indicates whether the early average is zero |

The comparison window is the larger of two observations or one third of the available observation count, rounded down.

Percentage change is `null` when the early average is zero. The classifier uses a separate emerging rule in that case to avoid division by zero.

### Classification rules

The current configurable thresholds are defined in `trend_rules.py`.

| Rule | Threshold |
|---|---|
| Minimum observations | 4 |
| Minimum absolute change | 8 points |
| Minimum percentage change | 20% |
| Emerging initial average | At most 20 |
| Emerging absolute increase | At least 10 points |
| Emerging recent average | At least 30 |
| Zero-baseline emerging recent average | At least 15 |

Classification order:

1. Insufficient observations or missing required indicators produce `insufficient_data`.
2. A zero baseline with sufficient recent interest can produce `emerging`.
3. A low initial average with a substantial increase can produce `emerging`.
4. Meaningful positive percentage and absolute changes produce `growing`.
5. Meaningful negative percentage and absolute changes produce `declining`.
6. Other sufficiently populated series are classified as `stable`.

Thresholds are initial deterministic heuristics and require evaluation against representative real-world data before production use.

### Collection quality and confidence

Quality statuses:

- `live`: observations from a successful provider response.
- `seeded_fallback`: observations supplied through fallback data.
- `failed`: collection failed without usable fallback data.
- `insufficient`: no usable classification was available.

Confidence labels:

- `high`
- `moderate`
- `low`
- `unavailable`

Confidence is a heuristic data-quality label based on observation count, volatility, and fallback usage. It is not a statistical confidence interval or a probability that the classification is correct.

Fallback classifications are always assigned low confidence.

### Result structure

`TrendClassification` returns:

- `query`
- `source`
- `momentum`
- `quality_status`
- `confidence`
- `indicators`
- `reasons`
- `warnings`
- `fallback_used`
- `cache_hit`
- `classified_at`

The result can be converted to a JSON-compatible dictionary using `to_dict()`.

### Persistence boundary

Classification is not coupled to `persist_trend_status`.

The existing `public.trends.momentum` constraint permits:

- `emerging`
- `growing`
- `stable`
- `declining`

`insufficient_data` is a classifier-level outcome and must not be written into that database field.

The existing trends schema does not preserve individual historical Google Trends observation timestamps. This implementation does not claim to add historical observation persistence.

No live database writes are introduced by Day 8.

### Fixtures

- `fixtures/nlp/trend_classification_sample.json`
- `fixtures/nlp/trend_classification_scenarios.json`
- `fixtures/nlp/trend_classification_edge_cases.json`
- `fixtures/nlp/trend_classification_expected.json`

All classification fixtures are synthetic reference data, not live search activity.

### Tests

Test module:

`backend/tests/test_trend_classifier.py`

Run:

```cmd
set PYTHONPATH=backend
pytest backend\tests\test_trend_classifier.py -q
```

The tests cover expected momentum outcomes, insufficient observations, zero baselines, invalid values, timestamps, duplicate observations, irregular intervals, unsupported sources, collection failures, fallback data, cache metadata, and serialization.

### Known limitations

- Google Trends values are normalized relative interest indices, not absolute search volumes.
- Four observations are the minimum for classification, not a guarantee of statistical reliability.
- Classification thresholds are heuristic and may need domain-specific calibration.
- Irregular intervals are reported but are not resampled.
- Volatility is descriptive and does not establish trend significance.
- Fallback data is clearly identified and receives low confidence.
- No historical time-series persistence or automated scheduled classification is introduced.
- No live Google Trends or YouTube API call is required by the classifier tests.

## Day 6 — Audience Feedback Themes

### Endpoint

`POST /audience/themes?workspace_id={workspace_id}`

Requires an authenticated user who is a member of the requested workspace.

Request body:

- `min_cluster_size`: minimum HDBSCAN cluster size (2–500).
- `min_topic_size`: minimum BERTopic topic size (2–500).
- `top_n_words`: number of representative topic words (1–50).
- `language`: BERTopic language setting; defaults to `multilingual`.

### Data scope

The repository loads feedback using `feedback.workspace_id`.

For feedback linked to a post, the post must belong to a social account in the same workspace. Feedback without a post is retained only when its own workspace ID matches.

Sentiment language and metadata are included when available. Feedback text is the source text for clustering.

### Pipeline

1. Load workspace-scoped feedback.
2. Normalize text and optionally remove duplicate documents.
3. Generate embeddings through the configured embedding provider.
4. Cluster precomputed embeddings using BERTopic and HDBSCAN.
5. Generate readable theme labels through the shared LLM gateway.
6. Fall back to keyword-based labels if LLM labeling fails.
7. Evaluate clustering coverage and outliers.
8. Return theme counts and available post/platform comparisons.

### Provider boundaries

- Embeddings use the `EmbeddingProvider` interface.
- Clustering uses the `TopicClusterer` interface.
- Theme naming uses the `ThemeLabeler` interface.
- Gemini is the configured embedding and chat provider; provider-specific calls must remain behind these interfaces or the shared gateway.

Changing embedding models may require re-embedding existing documents if vector dimensions or model semantics change.

### Response

The response includes:

- Analysis status and document count.
- Theme IDs, labels, descriptions, keywords and counts.
- Theme percentages and associated document IDs.
- Available post and platform comparisons.
- Clustering evaluation metrics.
- Warnings, including insufficient data and outlier information.

Product comparisons are not populated until a verified feedback-to-product relationship is available.

### Failure handling

- `401`: missing or invalid authentication.
- `403`: user is not a workspace member.
- `422`: invalid analysis options.
- `502`: analysis provider or pipeline failure.
- `503`: repository or provider configuration unavailable.

### Limitations

Clustering quality depends on feedback volume, language consistency and embedding quality. Small datasets may return an `insufficient_data` result instead of themes. Outliers are not assigned to a theme.
