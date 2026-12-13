# Analytics API contract

Posting habits and best posting times for a workspace's published posts.

| | |
|---|---|
| Endpoint | `GET /api/v1/workspaces/{workspace_id}/analytics/habits` |
| Implementation | `backend/app/api/v1/analytics.py` |
| Calculations | `backend/app/analytics/posting_habits.py`, `backend/app/analytics/posting_time_analysis.py` |
| Fixtures | `fixtures/analytics/` |

The endpoint is read-only. It returns aggregates only: no post IDs, captions, tokens or other account details appear in the response.

## 1. Endpoint

```
GET /api/v1/workspaces/{workspace_id}/analytics/habits
```

| Path parameter | Type | Description |
|---|---|---|
| `workspace_id` | UUID | Workspace to analyse. A value that is not a UUID is rejected with `422`. |

## 2. Authentication and authorization

- The request must be authenticated as for the other `/api/v1` endpoints. A missing or invalid identity returns `401`.
- The authenticated user must be a member of `workspace_id`. A non-member receives `403` before any analytics data is read.
- The exact response bodies for `401` and `403` come from the shared authentication layer (`app.core.auth`) and are not defined by this endpoint.
- Data isolation: ownership comes from `social_accounts.workspace_id`. Posts are queried only for the account IDs of the requested workspace, and any returned post whose account is not one of them is dropped again before analysis.

## 3. Query parameters

| Parameter | Type | Required | Default | Constraints |
|---|---|---|---|---|
| `period_start` | date (`YYYY-MM-DD`) | No | none | Inclusive lower bound. |
| `period_end` | date (`YYYY-MM-DD`) | No | none | Inclusive upper bound. |
| `timezone` | string | No | `Asia/Kolkata` | IANA name, maximum 64 characters. |
| `min_sample_size` | integer | No | `3` | `>= 1`. |

### Validation

Validation runs before any database access. Any failure returns `422`.

- `period_start` and `period_end` must be valid calendar dates.
- If both are given, `period_start` must not be after `period_end`. A single-day period (`period_start == period_end`) is valid.
- `timezone` must be a valid IANA name (for example `Asia/Kolkata`, `UTC`, `America/New_York`).
- `min_sample_size` must be an integer of at least 1. Zero, negative, decimal and non-numeric values are rejected.

### Period behaviour

- Bounds are calendar dates in the requested `timezone`. A post is in the period when the local date of its `published_at` is on or after `period_start` and on or before `period_end`.
- Either bound may be omitted. A missing bound is inferred from the analysed posts: `period_start` becomes the local date of the earliest published post, `period_end` the local date of the latest.
- If both bounds are given and no posts match, the response still reports the requested period (for example `total_days: 7`) with zero counts.
- If a bound is omitted and there are no matching posts, the period cannot be inferred: `period_start` / `period_end` are `null` and `total_days` is `0`.
- The same period-filtered posts are passed to both the posting-habits and the posting-time calculations.

### Timezone behaviour

The timezone affects:

- which local calendar date a post belongs to (period bounds, active days, weekly buckets, inferred period);
- the local posting hour (0-23) used for posting-time recommendations.

Posting gaps use exact timestamps and do not depend on the timezone. The `timezone` field of the response echoes the name you sent.

## 4. Response

`200 OK`, `application/json`.

| Field | Type | Description |
|---|---|---|
| `workspace_id` | string (UUID) | The requested workspace. |
| `timezone` | string | IANA timezone used for the calculations. |
| `period_start` | string (`YYYY-MM-DD`) or `null` | Resolved first day of the period. |
| `period_end` | string (`YYYY-MM-DD`) or `null` | Resolved last day of the period. |
| `posting_habits` | object | Workspace-wide posting behaviour (section 4.1). |
| `posting_times` | object | Best posting hours per platform (section 4.2). |

### 4.1 `posting_habits`

Calculated over all platforms of the workspace combined. Only posts with status `published` (case-insensitive) and a valid `published_at` are counted. Naive timestamps are treated as UTC. Posts are deduplicated by post ID.

| Field | Type | Description |
|---|---|---|
| `period_start`, `period_end` | string or `null` | Same values as the top-level fields. |
| `frequency.total_published_posts` | integer | Published posts in the period. |
| `frequency.avg_posts_per_day` | number | `total_published_posts / total_days`, rounded to 4 decimals. `0.0` when `total_days` is 0. |
| `frequency.avg_posts_per_week` | number | Average posts per day times 7, rounded to 4 decimals. |
| `consistency.active_posting_days` | integer | Distinct local dates with at least one published post. |
| `consistency.total_days` | integer | Inclusive number of calendar days in the period; `0` if the period is unknown. |
| `consistency.consistency_percentage` | number | `active_posting_days / total_days * 100`, rounded to 2 decimals. |
| `content_type_mix[]` | array | One entry per content type, ordered by `count` descending, then `post_type` alphabetically. |
| `content_type_mix[].post_type` | string | Trimmed, lower-cased `post_type`; null or blank becomes `unknown`. |
| `content_type_mix[].count` | integer | Published posts of that type. |
| `content_type_mix[].percentage` | number | Share of all published posts, rounded to 2 decimals. |
| `gaps.gap_count` | integer | Number of intervals between consecutive posts (posts minus 1). |
| `gaps.average_gap_hours`, `median_gap_hours`, `longest_gap_hours` | number or `null` | Gap statistics in hours, rounded to 2 decimals. |
| `gaps.average_gap_days`, `median_gap_days`, `longest_gap_days` | number or `null` | The same statistics in days, rounded to 2 decimals. |
| `weekly_trend[]` | array | One entry per week, Monday to Sunday, oldest first. |
| `weekly_trend[].week_start` | string (date) | Monday of the week. |
| `weekly_trend[].week_end` | string (date) | Sunday of the week. |
| `weekly_trend[].post_count` | integer | Published posts in that week. |

Notes:

- Gaps are measured between consecutive published posts sorted by exact time, across all platforms. With fewer than two posts, `gap_count` is `0` and every gap statistic is `null`.
- `weekly_trend` covers every week from the week containing `period_start` to the week containing `period_end`, including weeks with zero posts. The first and last week can extend beyond the period; only posts inside the period are counted. It is an empty array when the period is unknown.

### 4.2 `posting_times`

Recommends the local hours of day with the highest average engagement rate, using the latest recorded metric snapshot of each post. Recommendations are never invented: when the data does not support them, the object says so with `status: "insufficient_data"` and a `reason`.

Top level:

| Field | Type | Description |
|---|---|---|
| `status` | string | `ok` if at least one platform has recommendations, otherwise `insufficient_data`. |
| `reason` | string or `null` | `null` when `ok`; otherwise a code from section 6. |
| `minimum_sample_size` | integer | The `min_sample_size` used. |
| `platforms[]` | array | One entry per platform that has eligible posts, ordered alphabetically. Empty when there are none. |

`platforms[]`:

| Field | Type | Description |
|---|---|---|
| `platform` | string | Trimmed, lower-cased platform name from the workspace's social account. |
| `status` | string | `ok` if any of its comparison groups is `ok`, otherwise `insufficient_data`. |
| `reason` | string or `null` | `null` when `ok`; otherwise a code from section 6. |
| `minimum_sample_size` | integer | The `min_sample_size` used. |
| `eligible_post_count` | integer | Published, deduplicated posts of this platform in the period, whether or not they have metrics. |
| `analyzed_post_count` | integer | Eligible posts that produced a finite engagement rate. |
| `comparison_groups[]` | array | One group per denominator source that has at least one analysed post, in the order `reach`, `impressions`, `views`. |

`comparison_groups[]`:

| Field | Type | Description |
|---|---|---|
| `platform` | string | Platform of the group. |
| `denominator_source` | string | `reach`, `impressions` or `views`. |
| `status` | string | `ok` or `insufficient_data`. |
| `reason` | string or `null` | `null` when `ok`; `no_qualifying_hours` otherwise. |
| `minimum_sample_size` | integer | The `min_sample_size` used. |
| `analyzed_post_count` | integer | Posts in this group (all hours). |
| `recommendations[]` | array | Up to 3 hours, best first. Empty when the group is `insufficient_data`. |

`recommendations[]`:

| Field | Type | Description |
|---|---|---|
| `platform` | string | Platform of the group. |
| `denominator_source` | string | Denominator used for every post in the group. |
| `rank` | integer | 1-based rank within the group. |
| `hour` | integer | Local hour of day, 0-23, in the requested timezone. `9` means 09:00-09:59. |
| `sample_count` | integer | Posts published in that hour within the group. |
| `average_engagement_rate` | number | Mean per-post engagement rate in percent, rounded to 2 decimals. |

## 5. How posting-time analysis works

### 5.1 Eligible posts

A post is analysed when it is published, has a valid `published_at`, and has a usable platform. Rows are deduplicated by post ID; snapshots of duplicate rows are pooled.

### 5.2 Metric snapshots

- Each post can have many snapshots in `post_metrics`. Only the **latest valid** snapshot (by `recorded_at`) is used; the order of the rows does not matter.
- A snapshot is valid when it has a parseable `recorded_at` and every metric it provides is a finite, non-negative number. Missing metrics (`null`) are allowed. Invalid snapshots are ignored.
- There is no fallback to an older snapshot when the latest valid one has no usable denominator; the post is excluded.

### 5.3 Engagement rate

```
engagement_rate = (likes + comments + shares) / denominator * 100
```

Missing likes, comments or shares count as 0. The result is a percentage.

### 5.4 Denominator precedence

The denominator is the first value that is greater than zero, in this order:

1. `reach`
2. `impressions`
3. `views`

The source is chosen once per post. If the resulting rate is not finite, the post is excluded and the next denominator is not tried. A post with no positive denominator is excluded.

### 5.5 Platform and source separation

Rates built on different denominators are not comparable. Posts are therefore grouped by **platform**, then **denominator source**, then **local hour**. Rates from different platforms or different sources are never averaged, pooled to reach the minimum sample size, or ranked together. A platform can therefore have several comparison groups (for example, most posts rated on `reach` and one on `views`).

### 5.6 Minimum sample size and ranking

- An hour qualifies when it has at least `min_sample_size` rated posts within one comparison group.
- Qualifying hours are ranked by average rate rounded to 2 decimals (descending), then by hour (ascending). The top 3 per group are returned.
- Averages are unweighted means of per-post rates.

## 6. Insufficient-data statuses and reason codes

`status` is always `ok` or `insufficient_data`. `reason` is `null` when `status` is `ok`.

| Level | Reason code | Meaning |
|---|---|---|
| `posting_times` | `no_posts` | No posts reached the analysis: the workspace has no social accounts or posts, or none fall within the requested period. |
| `posting_times` | `no_eligible_posts` | Posts reached the analysis, but none is published with a valid `published_at` and a usable platform. |
| `posting_times` | `no_platform_has_sufficient_data` | At least one platform has eligible posts, but none has recommendations. See each platform's own `reason`. |
| `platforms[]` | `no_valid_metric_snapshots` | None of the platform's eligible posts has a valid metric snapshot. |
| `platforms[]` | `no_usable_denominator` | Posts have valid snapshots, but the latest snapshot of none has a positive reach, impressions or views value. |
| `platforms[]` | `no_finite_engagement_rate` | Posts have a denominator, but no post produced a finite engagement rate (for example, a numeric overflow). |
| `platforms[]` | `no_qualifying_hours` | Rated posts exist, but no hour reaches `min_sample_size` in any comparison group. |
| `comparison_groups[]` | `no_qualifying_hours` | No hour in this group reaches `min_sample_size`. |

An `insufficient_data` platform can still appear next to an `ok` one. A platform is `ok` as soon as one of its groups is `ok`, even if its other groups are `insufficient_data`.

Posting habits do not use these codes: with no matching posts they return zero counts, `null` gap statistics and an empty `weekly_trend`.

## 7. Errors

| Status | When | Body |
|---|---|---|
| `401` | Request is not authenticated. | Defined by the shared authentication layer. |
| `403` | Authenticated user is not a member of the workspace. | Defined by the shared authentication layer. |
| `422` | Invalid timezone. | `{"detail": "Invalid timezone. Use an IANA name such as Asia/Kolkata."}` |
| `422` | `period_start` is after `period_end`. | `{"detail": "period_start must not be after period_end."}` |
| `422` | Malformed `workspace_id`, date, or `min_sample_size`; `timezone` longer than 64 characters. | FastAPI's standard validation error, with `detail` as a list of error objects. |
| `503` | The database or its configuration is unavailable. | `{"detail": "Could not load posting analytics."}` |

The `503` message is deliberately generic and never includes credentials or database error text.

## 8. Example

### Request

```bash
curl -G "https://api.example.com/api/v1/workspaces/00000000-0000-4000-8000-000000000001/analytics/habits" \
  -H "Authorization: Bearer <access_token>" \
  --data-urlencode "period_start=2026-11-02" \
  --data-urlencode "period_end=2026-11-29" \
  --data-urlencode "timezone=Asia/Kolkata" \
  --data-urlencode "min_sample_size=3"
```

The workspace ID is a placeholder. The data below is synthetic and comes from `fixtures/analytics/posting_time_sufficient.json`.

### Response `200 OK`

```json
{
  "workspace_id": "00000000-0000-4000-8000-000000000001",
  "timezone": "Asia/Kolkata",
  "period_start": "2026-11-02",
  "period_end": "2026-11-29",
  "posting_habits": {
    "period_start": "2026-11-02",
    "period_end": "2026-11-29",
    "frequency": {"total_published_posts": 15, "avg_posts_per_day": 0.5357, "avg_posts_per_week": 3.75},
    "consistency": {"active_posting_days": 15, "total_days": 28, "consistency_percentage": 53.57},
    "content_type_mix": [
      {"post_type": "reel", "count": 4, "percentage": 26.67},
      {"post_type": "image", "count": 3, "percentage": 20.0},
      {"post_type": "video", "count": 3, "percentage": 20.0},
      {"post_type": "carousel", "count": 2, "percentage": 13.33},
      {"post_type": "article", "count": 1, "percentage": 6.67},
      {"post_type": "short", "count": 1, "percentage": 6.67},
      {"post_type": "text", "count": 1, "percentage": 6.67}
    ],
    "gaps": {
      "gap_count": 14,
      "average_gap_hours": 41.14,
      "median_gap_hours": 24.75,
      "longest_gap_hours": 110.5,
      "average_gap_days": 1.71,
      "median_gap_days": 1.03,
      "longest_gap_days": 4.6
    },
    "weekly_trend": [
      {"week_start": "2026-11-02", "week_end": "2026-11-08", "post_count": 4},
      {"week_start": "2026-11-09", "week_end": "2026-11-15", "post_count": 3},
      {"week_start": "2026-11-16", "week_end": "2026-11-22", "post_count": 4},
      {"week_start": "2026-11-23", "week_end": "2026-11-29", "post_count": 4}
    ]
  },
  "posting_times": {
    "status": "ok",
    "reason": null,
    "minimum_sample_size": 3,
    "platforms": [
      {
        "platform": "instagram",
        "status": "ok",
        "reason": null,
        "minimum_sample_size": 3,
        "eligible_post_count": 9,
        "analyzed_post_count": 9,
        "comparison_groups": [
          {
            "platform": "instagram",
            "denominator_source": "reach",
            "status": "ok",
            "reason": null,
            "minimum_sample_size": 3,
            "analyzed_post_count": 8,
            "recommendations": [
              {"platform": "instagram", "denominator_source": "reach", "rank": 1, "hour": 19, "sample_count": 3, "average_engagement_rate": 9.67},
              {"platform": "instagram", "denominator_source": "reach", "rank": 2, "hour": 9, "sample_count": 3, "average_engagement_rate": 7.95}
            ]
          },
          {
            "platform": "instagram",
            "denominator_source": "views",
            "status": "insufficient_data",
            "reason": "no_qualifying_hours",
            "minimum_sample_size": 3,
            "analyzed_post_count": 1,
            "recommendations": []
          }
        ]
      },
      {
        "platform": "linkedin",
        "status": "insufficient_data",
        "reason": "no_qualifying_hours",
        "minimum_sample_size": 3,
        "eligible_post_count": 2,
        "analyzed_post_count": 2,
        "comparison_groups": [
          {
            "platform": "linkedin",
            "denominator_source": "impressions",
            "status": "insufficient_data",
            "reason": "no_qualifying_hours",
            "minimum_sample_size": 3,
            "analyzed_post_count": 2,
            "recommendations": []
          }
        ]
      },
      {
        "platform": "youtube",
        "status": "ok",
        "reason": null,
        "minimum_sample_size": 3,
        "eligible_post_count": 4,
        "analyzed_post_count": 4,
        "comparison_groups": [
          {
            "platform": "youtube",
            "denominator_source": "views",
            "status": "ok",
            "reason": null,
            "minimum_sample_size": 3,
            "analyzed_post_count": 4,
            "recommendations": [
              {"platform": "youtube", "denominator_source": "views", "rank": 1, "hour": 20, "sample_count": 3, "average_engagement_rate": 7.58}
            ]
          }
        ]
      }
    ]
  }
}
```

### Reading this response

- 15 posts were published over 28 days, on 15 different days: about 3.75 posts per week, active on 53.57% of days.
- Instagram has two comparison groups. Eight posts are rated on `reach`; 19:00-19:59 (9.67%) ranks above 09:00-09:59 (7.95%). The hour 12:00 has only two posts, so it does not qualify. The one post that had only `views` is a separate group and cannot be recommended.
- YouTube is rated on `views`. Only 20:00-20:59 has three posts; the fourth post is alone in its hour.
- LinkedIn has two posts, below the minimum of 3, so it has no recommendation. The top-level status is still `ok` because other platforms have recommendations.
- The `reach` rate of Instagram and the `views` rate of YouTube must not be compared with each other.

### Insufficient-data example

`posting_times` for a workspace where no platform can be recommended (from `fixtures/analytics/posting_time_insufficient.json`). Posting habits are still returned.

```json
{
  "status": "insufficient_data",
  "reason": "no_platform_has_sufficient_data",
  "minimum_sample_size": 3,
  "platforms": [
    {
      "platform": "instagram",
      "status": "insufficient_data",
      "reason": "no_usable_denominator",
      "minimum_sample_size": 3,
      "eligible_post_count": 3,
      "analyzed_post_count": 0,
      "comparison_groups": []
    },
    {
      "platform": "tiktok",
      "status": "insufficient_data",
      "reason": "no_qualifying_hours",
      "minimum_sample_size": 3,
      "eligible_post_count": 2,
      "analyzed_post_count": 2,
      "comparison_groups": [
        {
          "platform": "tiktok",
          "denominator_source": "views",
          "status": "insufficient_data",
          "reason": "no_qualifying_hours",
          "minimum_sample_size": 3,
          "analyzed_post_count": 2,
          "recommendations": []
        }
      ]
    },
    {
      "platform": "youtube",
      "status": "insufficient_data",
      "reason": "no_valid_metric_snapshots",
      "minimum_sample_size": 3,
      "eligible_post_count": 3,
      "analyzed_post_count": 0,
      "comparison_groups": []
    }
  ]
}
```

## 9. Interpreting the results

- **Frequency and consistency.** Frequency shows how much is posted; consistency shows how evenly it is spread. The same number of posts can give a low consistency percentage if they are clustered on a few days.
- **Content-type mix.** Shows what share of posts each type makes up. It does not say which type performs better.
- **Gaps.** A median much lower than the average, or a long `longest_gap_*`, indicates occasional long breaks.
- **Weekly trend.** Use it to spot drops to zero or growing or shrinking activity. Edge weeks can be partial.
- **Posting times.** Treat a recommendation as "posts published at this hour had the highest average engagement rate in this data". Prefer groups with a `sample_count` well above the minimum, and read the denominator source with every rate.
- **`insufficient_data` is a result, not a failure.** Use the reason code to see what is missing (metrics not synced, no usable reach/impressions/views, or too few posts per hour).

## 10. Limitations

- Only the latest valid snapshot of each post is used. Posts measured at different ages (for example, one day versus one month after publishing) are compared as recorded.
- Engagement counts likes, comments and shares only. Other interactions (saves, clicks and so on) are not included.
- The denominator source differs by platform and by post. Rates based on `reach`, `impressions` and `views` are different measures and are never combined, so there is no single cross-platform ranking.
- Results are per hour of the day in the chosen timezone. Days of the week are not analysed, and the timezone is the one requested, not necessarily the audience's.
- Small samples are noisy. The minimum sample size only filters out hours with fewer posts; it does not guarantee statistical significance. Recommendations show correlation in past data, not that a posting time causes better engagement.
- Content type, topic and audience size are not controlled for, so a best hour can partly reflect which kinds of posts were published then.
- Posting habits combine all platforms of the workspace; they are not broken down by platform.
- Posts without status `published`, without a valid `published_at`, or (for posting times) without a usable platform are ignored.
- The period filters on `published_at`, not on when metrics were recorded.
- The calculation sees only the data stored in `posts` and `post_metrics`. Missing or delayed metric syncs lower the number of analysable posts.
