# Analytics Contract

## 1. Overview

The analytics module provides a common format for social media metrics.
It allows different platform adapters, such as YouTube and mock adapters,
to provide metrics in a consistent structure.



The module contains:

- `metric_model.py`: Defines the common NormalizedMetrics model.
- `normalizer.py`: Converts platform-specific metric names into common names.
- `ingestion.py`: Fetches posts and metrics through the PlatformAdapter
  interface and stores them in the database.

## 2. Common Metric Model

All platforms use the `NormalizedMetrics` model.

| Field | Type | Description |
|---|---|---|
| platform | string | Platform name |
| platform_post_id | string | Platform-specific post ID |
| views | integer or null | Number of views |
| reach | integer or null | Number of unique accounts reached |
| impressions | integer or null | Number of impressions |
| likes | integer or null | Number of likes |
| comments | integer or null | Number of comments |
| shares | integer or null | Number of shares |
| recorded_at | datetime or null | Metric snapshot time |

## 3. Metric Normalization

The normalizer maps different platform metric names into common fields.

| Common field | Accepted aliases |
|---|---|
| views | views, view_count, viewCount |
| reach | reach, reach_count |
| impressions | impressions, impression_count |
| likes | likes, like_count, likeCount, reactions |
| comments | comments, comment_count, comments_count |
| shares | shares, share_count |

Missing or unavailable metrics remain null in the normalized model.

## 4. Adapter Contract

The ingestion service uses the existing PlatformAdapter interface.

- `fetch_posts(access_token, ...)` retrieves posts.
- `fetch_metrics(access_token, post_ids)` retrieves metrics.
- The adapter platform identifier determines the platform name.

The ingestion service does not manage platform credentials.
The caller supplies the access token.

## 5. Ingestion Workflow

1. Validate the social account ID and access token.
2. Fetch posts through the platform adapter.
3. Remove duplicate posts using platform post IDs.
4. Fetch metrics for the retrieved posts.
5. Normalize metrics into the common model.
6. Upsert posts into the posts table.
7. Retrieve database post IDs.
8. Store metric snapshots in the post_metrics table.

Posts are upserted using:

`social_account_id,platform_post_id`

Metric snapshots are upserted using:

`post_id,recorded_at`

## 6. Database Storage

The `posts` table stores the social account ID, platform post ID,
content, post type, and publication timestamp.

The `post_metrics` table stores:

- post_id
- views
- likes
- comments
- shares
- reach
- impressions
- recorded_at

The current database schema uses NOT NULL metric columns with a default
of zero. Therefore, unavailable metrics represented as null in the
normalized model are converted to zero at the database storage boundary.

This means the database currently does not distinguish an unavailable
metric from a genuine zero.

## 7. Example Normalized Output

```json
{
  "platform": "youtube",
  "platform_post_id": "video123",
  "views": 1000,
  "reach": null,
  "impressions": null,
  "likes": 100,
  "comments": 20,
  "shares": null,
  "recorded_at": null
}
```

## 8. Testing

The analytics tests verify:

- YouTube metric normalization.
- Alternative platform metric aliases.
- Missing metric handling.
- Conversion into a dictionary.
- Post deduplication during ingestion.
- Database storage of normalized metric values.
-
