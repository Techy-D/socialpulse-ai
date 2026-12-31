
# Analytics Contract

## Part 1: Ingestion & Normalization Contract

### 1. Overview

The analytics module provides a common format for social media metrics.
It allows different platform adapters, such as YouTube and mock adapters,
to provide metrics in a consistent structure.

The module contains:

- `metric_model.py`: Defines the common NormalizedMetrics model.
- `normalizer.py`: Converts platform-specific metric names into common names.
- `ingestion.py`: Fetches posts and metrics through the PlatformAdapter
  interface and stores them in the database.

### 2. Common Metric Model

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

### 3. Metric Normalization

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

### 4. Adapter Contract

The ingestion service uses the existing PlatformAdapter interface.

- `fetch_posts(access_token, ...)` retrieves posts.
- `fetch_metrics(access_token, post_ids)` retrieves metrics.
- The adapter platform identifier determines the platform name.

The ingestion service does not manage platform credentials.
The caller supplies the access token.

### 5. Ingestion Workflow

1. Validate the social account ID and access token.
2. Fetch posts through the platform adapter.
3. Remove duplicate posts using platform post IDs. YouTube rows are marked published
   only after the adapter verifies public privacy, processed upload state, no scheduled
   `publishAt`, and a valid past provider timestamp.
4. Fetch metrics for the retrieved posts.
5. Normalize metrics into the common model.
6. Upsert posts into the posts table, marking only verified public YouTube records as
   published.
7. Retrieve database post IDs.
8. Store metric snapshots in the post_metrics table with explicit `metric_snapshot` values
   and per-metric availability. Missing or unsupported metrics are unavailable, not measured
   zeroes; historical rows without metadata have unknown availability.

Posts are upserted using:

`social_account_id,platform_post_id`

Metric snapshots use the immutable identity:

`post_id,recorded_at`

Persistence performs conflict-ignoring insertion and read-back. An identical replay
is reported as persisted; different content for an existing identity is reported as
`conflict` and the original values are retained. The database migration also adds an
update guard so legacy upsert writers cannot mutate snapshot content.

Unverified or unsupported-platform rows do not receive a newly assigned `published`
status. An upsert omits status in that case, preserving any existing value rather than
overwriting it with an unverified classification.

### 6. Database Storage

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

### 7. Example Normalized Output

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

8. Testing

The analytics tests verify:
• YouTube metric normalization.
• Alternative platform metric aliases.
• Missing metric handling.
• Conversion into a dictionary.
• Post deduplication during ingestion.
• Database storage of normalized metric values.

# Analytics API contract

Posting habits, best posting times and evidence-backed strategy analysis for a workspace's published posts.

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/v1/workspaces/{workspace_id}/analytics/habits` | GET | Posting habits and posting-time analysis. |
| `/api/v1/workspaces/{workspace_id}/analytics/strategy` | GET | Deterministic strategy findings and ranked actions, with an optional LLM explanation. |

| Component | Location |
|---|---|
| API implementation | `backend/app/api/v1/analytics.py` |
| Posting habits calculations | `backend/app/analytics/posting_habits.py` |
| Posting-time calculations | `backend/app/analytics/posting_time_analysis.py` |
| Strategy analysis | `backend/app/analytics/strategy_analysis.py` |
| Strategy explanation agent | `backend/app/llm/agents/strategy_agent.py` |
| Strategy explanation schema | `backend/app/llm/schemas/strategy_explanation.py` |
| Strategy explanation prompt | `backend/app/llm/prompts/v1/strategy_explanation.txt` |
| Fixtures | `fixtures/analytics/` |

Both endpoints are read-only. They return aggregates and analysis only: no post IDs, captions, tokens or other account credentials appear in the response.

---

## 1. Authentication and authorization

Both endpoints use the shared authentication and workspace authorization layer.

- The request must be authenticated as for the other `/api/v1` endpoints. A missing or invalid identity returns `401`.
- The authenticated user must be a member of `workspace_id`. A non-member receives `403` before analytics data is read.
- The exact response bodies for `401` and `403` come from the shared authentication layer (`app.core.auth`) and are not defined by these endpoints.
- Data isolation: ownership comes from `social_accounts.workspace_id`. Posts are queried only for the account IDs of the requested workspace, and any returned post whose account is not one of them is dropped again before analysis.

## 2. Query parameters

Both endpoints accept the same query parameters.

| Parameter | Type | Required | Default | Constraints |
|---|---|---|---|---|
| `period_start` | date (`YYYY-MM-DD`) | No | none | Inclusive lower bound. |
| `period_end` | date (`YYYY-MM-DD`) | No | none | Inclusive upper bound. |
| `timezone` | string | No | `Asia/Kolkata` | IANA name, maximum 64 characters. |
| `min_sample_size` | integer | No | `3` | `>= 1`. |

### Validation

Validation runs before database access. Any failure returns `422`.

- `period_start` and `period_end` must be valid calendar dates.
- If both are given, `period_start` must not be after `period_end`. A single-day period is valid.
- `timezone` must be a valid IANA name, such as `Asia/Kolkata`, `UTC` or `America/New_York`.
- `min_sample_size` must be an integer of at least 1. Zero, negative, decimal and non-numeric values are rejected.

### Period behaviour

- Bounds are calendar dates in the requested timezone.
- A post is in the period when the local date of its `published_at` is on or after `period_start` and on or before `period_end`.
- Either bound may be omitted. A missing bound is inferred from the analysed posts: `period_start` becomes the local date of the earliest published post, and `period_end` the local date of the latest.
- If both bounds are given and no posts match, the response still reports the requested period.
- If a bound is omitted and there are no matching posts, the period cannot be inferred: `period_start` and `period_end` are `null`.
- The same period-filtered posts and timezone are used to build both posting-habits and posting-time analytics.

### Timezone behaviour

The timezone affects:

- Which local calendar date a post belongs to.
- Period bounds, active days, weekly buckets and inferred periods.
- The local posting hour (0–23) used for posting-time recommendations.

Posting gaps use exact timestamps and do not depend on the timezone. The `timezone` response field echoes the requested timezone.

---

## 3. Posting habits and best posting times

### Endpoint

`GET /api/v1/workspaces/{workspace_id}/analytics/habits`

Returns workspace-wide posting behaviour and posting-time analysis.

### Response

`200 OK`, `application/json`.

| Field | Type | Description |
|---|---|---|
| `workspace_id` | string (UUID) | Requested workspace. |
| `timezone` | string | IANA timezone used for calculations. |
| `period_start` | string or `null` | Resolved first day of the period. |
| `period_end` | string or `null` | Resolved last day of the period. |
| `posting_habits` | object | Workspace-wide posting behaviour. |
| `posting_times` | object | Best posting hours per platform and denominator source. |

### 3.1 `posting_habits`

Calculated over all platforms of the workspace combined. Only posts with status `published` (case-insensitive) and a valid `published_at` are counted. Naive timestamps are treated as UTC. Posts are deduplicated by post ID.

| Field | Type | Description |
|---|---|---|
| `period_start`, `period_end` | string or `null` | Same values as the top-level fields. |
| `frequency.total_published_posts` | integer | Published posts in the period. |
| `frequency.avg_posts_per_day` | number | `total_published_posts / total_days`, rounded to 4 decimals. `0.0` when `total_days` is 0. |
| `frequency.avg_posts_per_week` | number | Average posts per day multiplied by 7, rounded to 4 decimals. |
| `consistency.active_posting_days` | integer | Distinct local dates with at least one published post. |
| `consistency.total_days` | integer | Inclusive number of calendar days in the period; `0` if the period is unknown. |
| `consistency.consistency_percentage` | number | `active_posting_days / total_days * 100`, rounded to 2 decimals. |
| `content_type_mix[]` | array | One entry per content type, ordered by count descending, then post type alphabetically. |
| `content_type_mix[].post_type` | string | Trimmed, lower-cased post type; null or blank becomes `unknown`. |
| `content_type_mix[].count` | integer | Published posts of that type. |
| `content_type_mix[].percentage` | number | Share of all published posts, rounded to 2 decimals. |
| `gaps.gap_count` | integer | Number of intervals between consecutive posts. |
| `gaps.average_gap_hours`, `median_gap_hours`, `longest_gap_hours` | number or `null` | Gap statistics in hours, rounded to 2 decimals. |
| `gaps.average_gap_days`, `median_gap_days`, `longest_gap_days` | number or `null` | Same gap statistics in days, rounded to 2 decimals. |
| `weekly_trend[]` | array | One entry per week, Monday to Sunday, oldest first. |
| `weekly_trend[].week_start` | string (date) | Monday of the week. |
| `weekly_trend[].week_end` | string (date) | Sunday of the week. |
| `weekly_trend[].post_count` | integer | Published posts in that week. |

Notes:

- Gaps are measured between consecutive published posts sorted by exact time, across all platforms.
- With fewer than two posts, `gap_count` is `0` and every gap statistic is `null`.
- `weekly_trend` covers every week from the week containing `period_start` to the week containing `period_end`, including weeks with zero posts.
- The first and last week can extend beyond the period; only posts inside the period are counted.
- `weekly_trend` is empty when the period is unknown.

### 3.2 `posting_times`

Recommends local hours of the day with the highest average engagement rate, using the latest recorded metric snapshot of each post.

Recommendations are not invented. When the data does not support them, the response reports `status: "insufficient_data"` and a reason.

**Top level**

| Field | Type | Description |
|---|---|---|
| `status` | string | `ok` if at least one platform has recommendations; otherwise `insufficient_data`. |
| `reason` | string or `null` | `null` when `ok`; otherwise a reason code. |
| `minimum_sample_size` | integer | The requested `min_sample_size`. |
| `platforms[]` | array | One entry per platform with eligible posts, ordered alphabetically. |

**`platforms[]`**

| Field | Type | Description |
|---|---|---|
| `platform` | string | Trimmed, lower-cased platform name. |
| `status` | string | `ok` if any comparison group is `ok`; otherwise `insufficient_data`. |
| `reason` | string or `null` | `null` when `ok`; otherwise a reason code. |
| `minimum_sample_size` | integer | Requested minimum sample size. |
| `eligible_post_count` | integer | Published, deduplicated posts of this platform in the period, whether or not they have metrics. |
| `analyzed_post_count` | integer | Eligible posts that produced a finite engagement rate. |
| `comparison_groups[]` | array | One group per denominator source with at least one analysed post, ordered `reach`, `impressions`, `views`. |

**`comparison_groups[]`**

| Field | Type | Description |
|---|---|---|
| `platform` | string | Platform of the group. |
| `denominator_source` | string | `reach`, `impressions` or `views`. |
| `status` | string | `ok` or `insufficient_data`. |
| `reason` | string or `null` | `null` when `ok`; `no_qualifying_hours` otherwise. |
| `minimum_sample_size` | integer | Requested minimum sample size. |
| `analyzed_post_count` | integer | Posts in this group across all hours. |
| `recommendations[]` | array | Up to 3 hours, best first. Empty when the group is insufficient. |

**`recommendations[]`**

| Field | Type | Description |
|---|---|---|
| `platform` | string | Platform of the group. |
| `denominator_source` | string | Denominator used for every post in the group. |
| `rank` | integer | 1-based rank within the group. |
| `hour` | integer | Local hour of day, 0–23, in the requested timezone. |
| `sample_count` | integer | Posts published in that hour within the group. |
| `average_engagement_rate` | number | Mean per-post engagement rate in percent, rounded to 2 decimals. |

## 4. How posting-time analysis works

### 4.1 Eligible posts

A post is analysed when it is published, has a valid `published_at`, and has a usable platform. Rows are deduplicated by post ID; snapshots from duplicate rows are pooled.

### 4.2 Metric snapshots

- Each post can have many snapshots in `post_metrics`. Only the latest valid snapshot by `recorded_at` is used.
- A snapshot is valid when it has a parseable `recorded_at` and every metric it provides is a finite, non-negative number.
- Missing metrics (`null`) are allowed.
- Invalid snapshots are ignored.
- There is no fallback to an older snapshot when the latest valid one has no usable denominator; the post is excluded.

### 4.3 Engagement rate

`engagement_rate = (likes + comments + shares) / denominator * 100`

Missing likes, comments or shares count as 0. The result is a percentage.

### 4.4 Denominator precedence

The denominator is the first value greater than zero, in this order:

1. `reach`
2. `impressions`
3. `views`

The source is chosen once per post. If the resulting rate is not finite, the post is excluded and the next denominator is not tried. A post with no positive denominator is excluded.

### 4.5 Platform and source separation

Rates built on different denominators are not comparable.

Posts are grouped by platform, then denominator source, then local hour. Rates from different platforms or different sources are never averaged, pooled to reach the minimum sample size, or ranked together.

A platform can therefore have several comparison groups.

### 4.6 Minimum sample size and ranking

- An hour qualifies when it has at least `min_sample_size` rated posts within one comparison group.
- Qualifying hours are ranked by average rate rounded to 2 decimals, descending, then by hour ascending.
- The top 3 per group are returned.
- Averages are unweighted means of per-post rates.

---

## 5. Evidence-backed strategy analysis

### Endpoint

`GET /api/v1/workspaces/{workspace_id}/analytics/strategy`

The strategy endpoint turns the existing posting-habits and posting-time analytics into deterministic findings, limitations and ranked actions.

It does not recalculate the underlying metrics. The strategy engine consumes `PostingHabits` and `PostingTimeAnalysis` results produced from the same filtered posts and timezone.

The deterministic analysis is the primary result. An LLM is used only to explain the computed findings and actions. It does not calculate metrics, create findings, change priorities or invent recommendations.

### 5.1 Response structure

`200 OK`, `application/json`.

| Field | Type | Description |
|---|---|---|
| `workspace_id` | string (UUID) | Requested workspace. |
| `timezone` | string | Timezone used by the analytics calculations. |
| `period_start` | string or `null` | Resolved first day of the period. |
| `period_end` | string or `null` | Resolved last day of the period. |
| `analysis` | object | Deterministic strategy analysis. |
| `explanation_status` | string | `ok` or `unavailable`. |
| `explanation` | object or `null` | Validated LLM explanation when available; otherwise `null`. |

### 5.2 Analysis object

The `analysis` object is generated by `StrategyAnalysis.to_dict()`.

| Field | Type | Description |
|---|---|---|
| `status` | string | Overall evidence status: `ok`, `partial` or `insufficient_data`. |
| `reason` | string or `null` | Overall reason code, when applicable. |
| `posting_habits` | object | Status and reason for the posting-habits section. |
| `posting_times` | object | Status and reason for the posting-time section. |
| `strengths[]` | array | Evidence-backed positive findings. |
| `weaknesses[]` | array | Evidence-backed weaknesses. |
| `limitations[]` | array | Constraints or gaps affecting interpretation. |
| `actions[]` | array | Prioritized actions with evidence and references to findings. |

Each section-status object contains:

| Field | Type | Description |
|---|---|---|
| `status` | string | `ok` or `insufficient_data`. |
| `reason` | string or `null` | Reason when the section has insufficient evidence. |

### 5.3 Overall analysis statuses

| Status | Meaning |
|---|---|
| `ok` | Both posting-habits and posting-time sections have sufficient evidence for their analysis. |
| `partial` | Exactly one section has sufficient evidence. |
| `insufficient_data` | Neither section has sufficient evidence. |

Overall reason codes:

| Reason | Meaning |
|---|---|
| `partial_evidence` | Only one of the two sections has sufficient evidence. |
| `insufficient_evidence` | Data exists, but neither section has sufficient evidence. |
| `no_data` | Neither section has usable data. |

A section can be insufficient while the other section still provides useful findings and actions.

### 5.4 Findings

Both `strengths[]` and `weaknesses[]` contain finding objects.

| Field | Type | Description |
|---|---|---|
| `id` | string | Stable finding identifier. |
| `code` | string | Finding type. |
| `platform` | string or `null` | Platform scope, when applicable. |
| `denominator_source` | string or `null` | Metric denominator scope, when applicable. |
| `summary` | string | Deterministic description of the observed result. |
| `evidence` | array | References to the source analytics data supporting the finding. |

Finding identifiers use the form `strength.<code>` or `weakness.<code>`, with platform and denominator suffixes when applicable.

Examples include:

- `strength.active_every_week`
- `strength.weekly_volume_up`
- `strength.leading_posting_hour.instagram.reach`
- `weakness.inactive_weeks`
- `weakness.weekly_volume_down`

The exact findings depend on the available input data.

### 5.5 Limitations

Each limitation contains:

| Field | Type | Description |
|---|---|---|
| `id` | string | Stable limitation identifier. |
| `code` | string | Limitation reason. |
| `platform` | string or `null` | Platform scope, when applicable. |
| `denominator_source` | string or `null` | Denominator scope, when applicable. |
| `evidence` | array | Supporting source references. |

Examples include:

- `limitation.posting_habits.habits_not_split_by_platform`
- `limitation.posting_habits.content_performance_not_analyzed`
- `limitation.posting_habits.unknown_post_types`
- Platform-specific posting-time limitations such as `no_valid_metric_snapshots`.

Limitations describe what the available data cannot establish. They are not themselves proof of poor performance.

### 5.6 Evidence references

Each evidence item contains:

| Field | Type | Description |
|---|---|---|
| `source` | string | Source analytics object: `posting_habits` or `posting_time_analysis`. |
| `path` | string | Dot-separated path into that source object's `to_dict()` output. |
| `value` | any | The value read from that exact path. |

Evidence paths can include list indexes.

For example, a path such as `weekly_trend.1.post_count` identifies the `post_count` value of the second weekly-trend entry.

Evidence values are copied from the analytics inputs. They are not generated by the LLM.

### 5.7 Actions

Each action contains:

| Field | Type | Description |
|---|---|---|
| `id` | string | Stable action identifier. |
| `code` | string | Action type. |
| `priority` | string | `high`, `medium` or `low`. |
| `rank` | integer | 1-based overall action rank. |
| `platform` | string or `null` | Platform scope, when applicable. |
| `denominator_source` | string or `null` | Metric denominator scope, when applicable. |
| `title` | string | Deterministic action description. |
| `finding_ids` | array of strings | Findings supporting the action. |
| `evidence` | array | Source evidence supporting the action. |

Action ranking is deterministic:

1. Priority: `high`, then `medium`, then `low`.
2. Declared action-type order within the same priority.
3. Action ID as the final tie-breaker.

The declared action-type order is:

1. `fill_inactive_weeks`
2. `restore_weekly_volume`
3. `test_posting_hour`
4. `record_metrics`
5. `build_hour_sample`
6. `label_post_types`

Only actions that are generated from the available evidence are returned. Ranks are assigned consecutively after sorting.

Engagement rates do not influence action ranking.

### 5.8 Strategy analysis rules

The strategy engine follows these rules:

**Posting habits**

- Habit findings are workspace-wide because the posting-habits input is not split by platform.
- Weekly findings use only weeks lying wholly inside the requested period.
- At least two complete weeks are required for weekly analysis.
- A week with zero published posts can produce an inactive-week weakness and a corresponding action.
- A change in weekly volume is reported only when the last two complete weeks have different post counts.
- Content-type counts describe frequency, not content performance.
- Unknown post types can produce a limitation and a labeling action.

**Posting times**

- A leading hour requires at least two qualifying hours in the same platform and denominator group.
- The leading hour must have a strictly higher average engagement rate than the second hour.
- Tied top hours or only one qualifying hour do not produce a leading-hour finding.
- A leading-hour finding describes an observed difference, not a cause.
- Platform and denominator groups are never pooled.

**Input consistency**

Both analytics inputs should be built from the same filtered posts and timezone. The strategy engine cannot independently verify this from their serialized outputs.

### 5.9 LLM explanation

The explanation is supplemental to the deterministic analysis.

When generation succeeds and the result passes schema and ID validation:

- `explanation_status` is `ok`.
- `explanation` contains a validated `StrategyExplanation` object.

The explanation object contains:

| Field | Type | Description |
|---|---|---|
| `summary` | string | Concise overview of the supplied strategy analysis. |
| `findings[]` | array | Explanations for deterministic findings. |
| `findings[].finding_id` | string | Exact ID of a finding in the deterministic analysis. |
| `findings[].explanation` | string | Explanation of that finding using supplied evidence. |
| `actions[]` | array | Explanations for deterministic actions. |
| `actions[].action_id` | string | Exact ID of an action in the deterministic analysis. |
| `actions[].explanation` | string | Explanation of the action using supplied evidence. |

The schema rejects unexpected fields. The agent also checks that the finding and action IDs match the deterministic analysis exactly and retain the expected order.

The LLM must:

- Explain only the supplied analysis.
- Preserve the supplied finding and action identifiers.
- Avoid inventing metrics, findings, limitations or actions.
- Avoid recalculating engagement rates or changing action rankings.
- Preserve platform and denominator distinctions.
- Treat observed differences as correlations, not proof of causation.
- Avoid interpreting content-type frequency as content performance.
- Respect insufficient and partial evidence.

### 5.10 Explanation unavailable

If explanation generation, JSON parsing, schema validation or ID/order validation fails:

- `explanation_status` is `unavailable`.
- `explanation` is `null`.
- The deterministic `analysis` remains in the response.

An LLM failure does not discard the computed strategy analysis and does not by itself turn the request into an API error.

The endpoint logs the failure without returning provider details or sensitive exception messages to the client.

---

## 6. Insufficient-data statuses and reason codes

### Posting-time reason codes

| Level | Reason code | Meaning |
|---|---|---|
| `posting_times` | `no_posts` | No posts reached the analysis. |
| `posting_times` | `no_eligible_posts` | Posts reached the analysis, but none is published with a valid `published_at` and usable platform. |
| `posting_times` | `no_platform_has_sufficient_data` | At least one platform has eligible posts, but none has recommendations. |
| `platforms[]` | `no_valid_metric_snapshots` | None of the platform's eligible posts has a valid metric snapshot. |
| `platforms[]` | `no_usable_denominator` | Valid snapshots exist, but none has a positive reach, impressions or views value. |
| `platforms[]` | `no_finite_engagement_rate` | No post produced a finite engagement rate. |
| `platforms[]` | `no_qualifying_hours` | No hour reaches the minimum sample size in any comparison group. |
| `comparison_groups[]` | `no_qualifying_hours` | No hour in this group reaches the minimum sample size. |

An insufficient-data platform can appear alongside an `ok` platform. A platform is `ok` as soon as one of its groups is `ok`.

### Strategy reason codes

| Level | Reason code | Meaning |
|---|---|---|
| Overall analysis | `partial_evidence` | Exactly one analytics section is sufficient. |
| Overall analysis | `insufficient_evidence` | Data exists, but neither section is sufficient. |
| Overall analysis | `no_data` | Neither section has usable data. |
| Posting-habits section | `no_posts` | No published posts are available. |
| Posting-habits section | `insufficient_history` | Fewer than two complete weeks lie wholly inside the period. |
| Posting-times section | Source reason | The posting-time analysis has no usable platform data or recommendations. |
| Strategy limitation | `habits_not_split_by_platform` | Habit analytics combine platforms. |
| Strategy limitation | `content_performance_not_analyzed` | Content-type counts do not establish performance. |
| Strategy limitation | `unknown_post_types` | One or more published posts have unknown content types. |
| Strategy limitation | `no_comparable_hours` | No comparison group has two qualifying hours with a strictly higher leading hour. |
| Strategy limitation | `single_qualifying_hour` | Only one hour qualifies in a comparison group. |
| Strategy limitation | `tied_top_hours` | The top two qualifying hours have equal average rates. |
| Strategy limitation | `insufficient_history` | Not enough complete weeks are available for weekly analysis. |

Posting-habits analysis with no matching posts returns zero counts, null gap statistics and an empty weekly trend.

An insufficient-data result is a valid analytical outcome, not a server failure.

---

## 7. Errors

| Status | When | Body |
|---|---|---|
| `401` | Request is not authenticated. | Defined by the shared authentication layer. |
| `403` | Authenticated user is not a member of the workspace. | Defined by the shared authentication layer. |
| `422` | Invalid timezone. | `{"detail": "Invalid timezone. Use an IANA name such as Asia/Kolkata."}` |
| `422` | `period_start` is after `period_end`. | `{"detail": "period_start must not be after period_end."}` |
| `422` | Malformed workspace UUID, date or `min_sample_size`; timezone longer than 64 characters. | FastAPI standard validation error. |
| `503` | Database or its configuration is unavailable. | `{"detail": "Could not load posting analytics."}` |

The `503` message is deliberately generic and never includes credentials or database error text.

LLM explanation failure is handled separately: the strategy endpoint can return `200 OK` with deterministic analysis and an unavailable explanation.

---

## 8. Examples

### 8.1 Habits endpoint request

```bash
curl -G "https://api.example.com/api/v1/workspaces/00000000-0000-4000-8000-000000000001/analytics/habits" \
  -H "Authorization: Bearer <access_token>" \
  --data-urlencode "period_start=2026-11-02" \
  --data-urlencode "period_end=2026-11-29" \
  --data-urlencode "timezone=Asia/Kolkata" \
  --data-urlencode "min_sample_size=3"
```

The workspace ID is a placeholder. The data below is synthetic and comes from `fixtures/analytics/posting_time_sufficient.json`.

### 8.2 Habits endpoint response

The following is a shortened illustration of the existing habits response. The fixture contains the complete response.

```json
{
  "workspace_id": "00000000-0000-4000-8000-000000000001",
  "timezone": "Asia/Kolkata",
  "period_start": "2026-11-02",
  "period_end": "2026-11-29",
  "posting_habits": {
    "frequency": {
      "total_published_posts": 15,
      "avg_posts_per_day": 0.5357,
      "avg_posts_per_week": 3.75
    },
    "consistency": {
      "active_posting_days": 15,
      "total_days": 28,
      "consistency_percentage": 53.57
    }
  },
  "posting_times": {
    "status": "ok",
    "reason": null,
    "minimum_sample_size": 3,
    "platforms": []
  }
}
```

### 8.3 Strategy endpoint request

```bash
curl -G "https://api.example.com/api/v1/workspaces/00000000-0000-4000-8000-000000000001/analytics/strategy" \
  -H "Authorization: Bearer <access_token>" \
  --data-urlencode "period_start=2026-11-02" \
  --data-urlencode "period_end=2026-11-22" \
  --data-urlencode "timezone=Asia/Kolkata" \
  --data-urlencode "min_sample_size=3"
```

### 8.4 Strategy endpoint response

The complete successful synthetic example is in `fixtures/analytics/strategy_sufficient.json`.

The following shortened example illustrates the response structure and deterministic action ordering:

```json
{
  "workspace_id": "00000000-0000-4000-8000-000000000001",
  "timezone": "Asia/Kolkata",
  "period_start": "2026-11-02",
  "period_end": "2026-11-22",
  "analysis": {
    "status": "ok",
    "reason": null,
    "posting_habits": {
      "status": "ok",
      "reason": null
    },
    "posting_times": {
      "status": "ok",
      "reason": null
    },
    "strengths": [
      {
        "id": "strength.weekly_volume_up",
        "code": "weekly_volume_up",
        "platform": null,
        "denominator_source": null,
        "summary": "Posts rose from 0 to 3 between the last two complete weeks.",
        "evidence": []
      },
      {
        "id": "strength.leading_posting_hour.instagram.reach",
        "code": "leading_posting_hour",
        "platform": "instagram",
        "denominator_source": "reach",
        "summary": "A leading posting-hour observation.",
        "evidence": []
      }
    ],
    "weaknesses": [
      {
        "id": "weakness.inactive_weeks",
        "code": "inactive_weeks",
        "platform": null,
        "denominator_source": null,
        "summary": "1 of 3 complete weeks had no published posts.",
        "evidence": []
      }
    ],
    "limitations": [],
    "actions": [
      {
        "id": "action.fill_inactive_weeks",
        "code": "fill_inactive_weeks",
        "priority": "high",
        "rank": 1,
        "platform": null,
        "denominator_source": null,
        "title": "Plan at least one post for every week.",
        "finding_ids": [
          "weakness.inactive_weeks"
        ],
        "evidence": []
      },
      {
        "id": "action.test_posting_hour.instagram.reach",
        "code": "test_posting_hour",
        "priority": "medium",
        "rank": 2,
        "platform": "instagram",
        "denominator_source": "reach",
        "title": "Test the observed leading hour.",
        "finding_ids": [
          "strength.leading_posting_hour.instagram.reach"
        ],
        "evidence": []
      },
      {
        "id": "action.record_metrics.linkedin",
        "code": "record_metrics",
        "priority": "low",
        "rank": 3,
        "platform": "linkedin",
        "denominator_source": null,
        "title": "Record valid engagement metrics.",
        "finding_ids": [],
        "evidence": []
      },
      {
        "id": "action.label_post_types",
        "code": "label_post_types",
        "priority": "low",
        "rank": 4,
        "platform": null,
        "denominator_source": null,
        "title": "Add missing post-type labels.",
        "finding_ids": [],
        "evidence": []
      }
    ]
  },
  "explanation_status": "ok",
  "explanation": {
    "summary": "A concise explanation of the supplied strategy analysis.",
    "findings": [],
    "actions": []
  }
}
```

The example is shortened for readability. Empty evidence and explanation arrays above are placeholders; use the complete fixture for the exact expected values and explanation schema.

### 8.5 Explanation unavailable

The complete unavailable example is in `fixtures/analytics/strategy_explanation_unavailable.json`.

The deterministic `analysis` remains the same as in the successful fixture. Only the explanation fields differ:

```json
{
  "explanation_status": "unavailable",
  "explanation": null
}
```

This is still a successful strategy response. The client should display the deterministic findings and actions without requiring an LLM explanation.

---

## 9. Interpreting the results

- **Frequency and consistency:** Frequency shows how much is posted; consistency shows how evenly it is spread.
- **Content-type mix:** Shows what share of posts each type makes up. It does not say which type performs better.
- **Gaps:** A median much lower than the average, or a long longest gap, indicates occasional long breaks.
- **Weekly trend:** Use it to spot inactive weeks and changes in publishing volume. Edge weeks can be partial.
- **Posting times:** Interpret a recommendation as an observed historical difference in the supplied data, not proof that the hour caused better engagement.
- **Strategy findings:** Read each finding together with its evidence and limitations.
- **Actions:** Follow the deterministic rank and priority. An action is not a guarantee of improved performance.
- **Insufficient data:** This is a valid result. Use the reason and limitations to understand what evidence is missing.
- **LLM explanation:** Treat it as explanatory text. The deterministic analysis remains authoritative.

## 10. Limitations

- Only the latest valid metric snapshot of each post is used. Posts measured at different ages can be compared as recorded.
- Engagement counts likes, comments and shares only. Other interactions are not included.
- Denominator sources differ by platform and post. Rates based on reach, impressions and views are never combined.
- Results are grouped by hour of day in the chosen timezone. Days of the week are not analysed.
- Small samples are noisy. The minimum sample size does not guarantee statistical significance.
- Posting-time differences show historical correlation, not causation.
- Content type, topic and audience size are not controlled for.
- Posting habits combine all platforms of the workspace and are not broken down by platform.
- Content-type counts do not establish content performance.
- The strategy engine cannot verify that its two input analytics objects were built from the same posts and timezone.
- Posts without published status, valid `published_at`, or (for posting times) a usable platform are ignored.
- The period filters on `published_at`, not on when metrics were recorded.
- Missing or delayed metric synchronization reduces the number of analysable posts.
- LLM explanations can be unavailable. The deterministic strategy analysis remains available independently.
## 11. Strategy analysis

The strategy endpoint converts the existing posting-habits and posting-time analytics into deterministic, evidence-backed findings and prioritized actions. An optional LLM-generated explanation makes those results easier to understand; it does not calculate or change the analytics.

### 11.1 Endpoint

```http
GET /api/v1/workspaces/{workspace_id}/analytics/strategy
```

The endpoint uses the same authentication, workspace membership, data isolation, query parameters, validation, period filtering and timezone behaviour described in sections 2 and 3.

It accepts:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `period_start` | date or omitted | none | Inclusive start date. |
| `period_end` | date or omitted | none | Inclusive end date. |
| `timezone` | string | `Asia/Kolkata` | IANA timezone used for both analytics calculations. |
| `min_sample_size` | integer | `3` | Minimum posts required in a posting-hour group. |

Both the posting-habits and posting-time inputs are computed from the same workspace posts, period and timezone.

### 11.2 Response

A successful request returns `200 OK`, including when the optional LLM explanation is unavailable.

| Field | Type | Description |
|---|---|---|
| `workspace_id` | UUID string | Requested workspace. |
| `timezone` | string | Timezone used for the calculations. |
| `period_start` | date or `null` | Resolved start of the analysis period. |
| `period_end` | date or `null` | Resolved end of the analysis period. |
| `analysis` | object | Deterministic findings, limitations, statuses and ranked actions. |
| `explanation_status` | string | `ok` or `unavailable`. |
| `explanation` | object or `null` | Validated LLM explanation, or `null` when unavailable. |

### 11.3 Deterministic analysis

The `analysis` object contains:

| Field | Description |
|---|---|
| `status` | Overall evidence status: `ok`, `partial` or `insufficient_data`. |
| `reason` | Overall reason code, or `null` when the analysis is `ok`. |
| `posting_habits` | Status and reason for the posting-habits analysis. |
| `posting_times` | Status and reason for the posting-time analysis. |
| `strengths` | Evidence-backed positive findings. |
| `weaknesses` | Evidence-backed issues or opportunities for improvement. |
| `limitations` | Data limitations that affect interpretation. |
| `actions` | Recommended actions in deterministic priority order. |

Each section status contains:

- `status`: `ok` or `insufficient_data`.
- `reason`: a reason code or `null`.

The overall status is determined by the two section statuses:

| Posting habits | Posting times | Overall status |
|---|---|---|
| `ok` | `ok` | `ok` |
| `ok` | `insufficient_data` | `partial` |
| `insufficient_data` | `ok` | `partial` |
| `insufficient_data` | `insufficient_data` | `insufficient_data` |

The overall reason is `null` for `ok`, `partial_evidence` for `partial`, and either `insufficient_evidence` or `no_data` when both sections are insufficient.

### 11.4 Findings and limitations

Each finding contains:

| Field | Description |
|---|---|
| `id` | Stable identifier for the finding. |
| `code` | Finding type, such as `weekly_volume_up`, `inactive_weeks` or `leading_posting_hour`. |
| `platform` | Platform name when the finding is platform-specific; otherwise `null`. |
| `denominator_source` | Metric denominator (`reach`, `impressions` or `views`) when relevant; otherwise `null`. |
| `summary` | Deterministic description of the observed result. |
| `evidence` | References to the source analytics data supporting the finding. |

Findings are separated into `strengths` and `weaknesses`.

Each limitation contains an `id`, `code`, optional `platform` and `denominator_source`, and its supporting `evidence`.

Evidence entries have this structure:

```json
{
  "source": "posting_habits",
  "path": "weekly_trend.1.post_count",
  "value": 0
}
```

`source` identifies the input analytics result:

- `posting_habits`
- `posting_time_analysis`

`path` is a dot-separated path into that input's `to_dict()` representation. Numeric segments identify list indexes. `value` is the actual value found at that path.

Evidence paths allow consumers to trace a finding back to the exact analytics data supporting it. They are not database record identifiers.

### 11.5 Strategy analysis rules

The strategy engine consumes `PostingHabits` and `PostingTimeAnalysis`. It does not recalculate their metrics.

Its rules are:

- **Platform scope:** Posting-habit findings are workspace-wide because the posting-habits input is not split by platform.
- **Weekly activity:** Weekly findings use only complete Monday-to-Sunday weeks lying wholly inside the requested period. At least two complete weeks are required.
- **Weekly changes:** The weekly-volume comparison uses the last two complete weeks.
- **Inactive weeks:** Complete weeks with zero published posts can produce an inactive-weeks finding and a high-priority action.
- **Posting-hour findings:** A leading hour requires at least two qualifying hours in the same platform and denominator group. The highest-ranked hour must have a strictly greater average engagement rate than the second-ranked hour.
- **No cross-group comparisons:** Rates from different platforms or denominator sources are never combined.
- **Content types:** Content-type counts describe frequency only. They do not establish which content type performs better.
- **Unknown content types:** Published posts with missing or unknown post types can produce a limitation and a `label_post_types` action.

A leading posting hour describes an observed difference in historical data. It does not establish that publishing at that hour causes higher engagement.

### 11.6 Actions and ranking

Each action contains:

| Field | Description |
|---|---|
| `id` | Stable action identifier. |
| `code` | Action type. |
| `priority` | `high`, `medium` or `low`. |
| `rank` | One-based position in the final action list. |
| `platform` | Applicable platform, or `null` for workspace-wide actions. |
| `denominator_source` | Applicable denominator source, or `null`. |
| `title` | Human-readable recommended action. |
| `finding_ids` | Findings supporting the action. |
| `evidence` | Source evidence supporting the action. |

Supported action types include:

| Action code | Priority | Purpose |
|---|---|---|
| `fill_inactive_weeks` | high | Plan at least one post in inactive complete weeks. |
| `restore_weekly_volume` | medium | Review the posting plan after a decrease in weekly volume. |
| `test_posting_hour` | medium | Collect more results to check whether a leading hour's observed advantage holds. |
| `record_metrics` | low | Record valid engagement metrics when usable metrics are unavailable. |
| `build_hour_sample` | low | Collect enough posts in comparable posting-hour groups. |
| `label_post_types` | low | Add missing post-type labels. |

Actions are ranked deterministically by:

1. Priority: high, medium, then low.
2. Declared action-type order within the same priority.
3. Action ID as the final tie-breaker.

Engagement rates do not influence action ranking. The rank is assigned after sorting and starts at `1`.

### 11.7 LLM explanation

The LLM explanation is supplementary. The deterministic `analysis` object is generated first and remains authoritative.

When explanation generation and validation succeed:

- `explanation_status` is `ok`.
- `explanation` contains a validated object with:
  - `summary`
  - `findings`
  - `actions`

Each finding explanation contains `finding_id` and `explanation`. Each action explanation contains `action_id` and `explanation`.

The explanation must preserve the deterministic finding IDs, action IDs and their expected ordering. It must not introduce new findings, actions, metrics, calculations or unsupported claims.

When generation or validation fails:

```json
{
  "explanation_status": "unavailable",
  "explanation": null
}
```

The endpoint still returns `200 OK` with the complete deterministic analysis. An LLM/provider failure must not remove or alter findings, limitations, evidence or ranked actions.

Explanation wording is not deterministic and may differ between requests. Consumers should use the IDs to associate explanations with their corresponding findings and actions.

### 11.8 Errors

The endpoint uses the same authentication, authorization, parameter validation and database error behaviour described in section 7.

| Status | When |
|---|---|
| `401` | Request is unauthenticated. |
| `403` | Authenticated user is not a member of the workspace. |
| `422` | Invalid workspace UUID, date, date range, timezone or minimum sample size. |
| `503` | Database access or configuration is unavailable. |

An LLM explanation failure is not an API error. It produces `explanation_status: "unavailable"` while preserving the `200 OK` response and deterministic analysis.

### 11.9 Example

The following is a shortened illustrative response. The complete synthetic examples are in:

- `fixtures/analytics/strategy_sufficient.json`
- `fixtures/analytics/strategy_explanation_unavailable.json`

```json
{
  "workspace_id": "00000000-0000-4000-8000-000000000001",
  "timezone": "Asia/Kolkata",
  "period_start": "2026-11-02",
  "period_end": "2026-11-22",
  "analysis": {
    "status": "ok",
    "reason": null,
    "posting_habits": {
      "status": "ok",
      "reason": null
    },
    "posting_times": {
      "status": "ok",
      "reason": null
    },
    "strengths": [],
    "weaknesses": [],
    "limitations": [],
    "actions": []
  },
  "explanation_status": "unavailable",
  "explanation": null
}
```

The empty arrays above are placeholders to keep this contract example concise; actual responses contain the findings, limitations and actions supported by the supplied data.

### 11.10 Interpretation and limitations

- Strategy findings are only as reliable as the underlying analytics inputs and available metric snapshots.
- Weekly findings require at least two complete weeks. Partial edge weeks are excluded from weekly comparisons.
- Posting habits are workspace-wide and cannot identify which platform caused a change in overall posting frequency.
- A leading hour is an observed historical difference, not a causal recommendation or guarantee of future performance.
- Denominator sources and platforms must remain separate when interpreting engagement rates.
- Content-type frequency does not measure content-type performance.
- Missing or delayed metrics can limit posting-time analysis and produce actions to improve metric coverage.
- LLM explanations are optional, may vary in wording, and must never be treated as a replacement for deterministic analysis.

Implementation references:

- `backend/app/analytics/strategy_analysis.py`
- `backend/app/llm/schemas/strategy_explanation.py`
- `backend/app/llm/agents/strategy_agent.py`
- `backend/app/api/v1/analytics.py`

---
# Part 3: Account Performance Baselines and Comparable Groups

## 1. Overview

The baseline module calculates account-level performance benchmarks and evaluates individual posts against comparable posts.


Implementation:
- `backend/app/analytics/baselines.py`
- `backend/tests/test_baselines.py`
- `fixtures/analytics/baselines_comparable_groups.json`

The module uses pandas for grouping and statistical calculations.

## 2. Comparable Group Definition

Posts are compared only when they share all five attributes:

| Field | Description |
|---|---|
| account_id | Social account identifier |
| platform | Social media platform |
| format | Content format or post type |
| topic | Post topic |
| time_bucket | Publication time category |

Time buckets:
- Morning: 05:00–11:59
- Afternoon: 12:00–16:59
- Evening: 17:00–20:59
- Night: 21:00–04:59

An explicit `time_bucket` takes precedence over deriving it from `published_at`.

## 3. Supported Metrics

The module calculates baselines for:

- Views
- Reach
- Impressions
- Likes
- Comments
- Shares

Only finite, non-negative numeric values are accepted. Missing or invalid metrics are excluded from that metric's calculation.

## 4. Statistical Calculations

For each comparable group and metric, the module calculates:

| Statistic | Description |
|---|---|
| Mean | Arithmetic average |
| Median | Middle value |
| Standard deviation | Population standard deviation |
| P25 | 25th percentile |
| P75 | 75th percentile |
| P90 | 90th percentile |

Percentiles use pandas' default linear interpolation.

## 5. Individual Post Scoring

Each eligible post receives:

- Metric value
- Percentile rank
- Z-score
- Performance flag

Classification rules:

| Condition | Flag |
|---|---|
| Percentile >= 90 OR z-score >= 2 | unusually_strong |
| Percentile <= 10 OR z-score <= -2 | unusually_weak |
| Otherwise | typical |

Percentile ranks use pandas average ranking for tied values.

When the standard deviation is zero, the z-score is set to zero.

## 6. Minimum Sample Size

The default minimum group size is 3.

If a group or individual metric has fewer valid observations than the configured minimum:
- The status is `insufficient_data`.
- The metric is not scored.
- Individual post flags are `not_scored`.

## 7. Function Contract

### `prepare_posts(posts)`

Converts input post records into a normalized pandas DataFrame.

### `calculate_baselines(posts, min_group_size=3)`

Calculates comparable-group statistics and individual post scores.

Returns:
- Overall status
- Reason
- Minimum group size
- Comparable groups
- Group-level metric statistics
- Individual post scores

## 8. Example Response

```json
{
  "status": "ok",
  "reason": null,
  "minimum_group_size": 3,
  "groups": [
    {
      "account_id": "account-1",
      "platform": "instagram",
      "format": "image",
      "topic": "education",
      "time_bucket": "morning",
      "sample_size": 5,
      "status": "ok",
      "metrics": {
        "views": {
          "status": "ok",
          "sample_size": 5,
          "mean": 30.0,
          "median": 30.0,
          "std_dev": 14.1421356237,
          "p25": 20.0,
          "p75": 40.0,
          "p90": 46.0
        }
      },
      "posts": [
        {
          "post_id": "post-1",
          "scores": {
            "views": {
              "status": "ok",
              "value": 10.0,
              "percentile": 20.0,
              "z_score": -1.41,
              "flag": "typical"
            }
          }
        }
      ]
    }
  ]
}
```

The example illustrates the response structure. Other metrics are returned when sufficient valid data is available.

## 9. Limitations

- Small comparable groups can produce unstable benchmarks.
- Percentile ranks describe relative position within the available sample.
- A strong or weak flag does not establish why a post performed that way.
- Time buckets use the timestamp's own hour; account-timezone conversion is not currently performed.
- Missing metrics are excluded rather than treated as zero.
- Topic quality depends on the topic labels supplied by the caller.
## Post Diagnosis

### Endpoint

`GET /workspaces/{workspace_id}/posts/{post_id}/diagnosis`

Returns a rule-based diagnosis of an individual social media post by comparing its performance with comparable posts from the same account.

### Response fields

The endpoint returns six fields:

| Field | Description |
|---|---|
| `observed_performance` | Actual available metrics for the selected post. |
| `benchmark` | Comparable-group details and metric statistics. |
| `explaining_factors` | Factors associated with the observed performance. |
| `evidence` | Metric-level comparisons, percentiles, z-scores, and performance flags. |
| `corrective_actions` | Suggested actions based on the comparison. |
| `confidence_indicator` | Confidence level based on the available comparison data. |

### Comparable-group selection

Posts are compared using the following attributes:

- Account
- Platform
- Format
- Topic
- Publishing-time bucket

The diagnosis engine excludes the target post from its comparison group. It uses the configured minimum group size to determine whether sufficient comparison data is available.

### Performance evaluation

The engine evaluates available metrics, including:

- Views
- Reach
- Impressions
- Likes
- Comments
- Shares

Percentile ranks and z-scores help identify unusually strong, unusually weak, or typical performance.

### Confidence and limitations

The confidence indicator reflects the amount of comparable data and the number of metrics that can be evaluated.

Diagnosis explanations describe statistical associations, not proven causes. Corrective actions are suggestions for further review and testing, not guarantees of improved performance.

When comparable data is insufficient, the endpoint returns an insufficient-data benchmark, a low confidence indicator, and a recommendation to collect more comparable data.

### Example fixture

A representative response is available at:

`fixtures/analytics/post_diagnosis.json`
## Dashboard overview

### Endpoint

`GET /api/v1/workspaces/{workspace_id}/dashboard/overview`

Returns a workspace-level summary and separate performance results for each platform. The endpoint does not combine incomparable platform metrics into a single workspace-wide performance total.

### Query parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `period_start` | Date, optional | `null` | Inclusive start date in the requested timezone. |
| `period_end` | Date, optional | `null` | Inclusive end date in the requested timezone. |
| `timezone` | IANA timezone string | `Asia/Kolkata` | Timezone used to interpret publication dates and trend buckets. |
| `platform` | String, optional | `null` | Restricts results to one platform. Values are trimmed and lower-cased. |

When both period bounds are omitted, the available eligible publication history is analysed. When one bound is omitted, the other bound is applied while the calculation layer resolves the available period.

The response contains the resolved `period_start` and `period_end`.

The current HTTP endpoint uses weekly trend granularity. The internal pure calculation engine supports both `day` and `week`, but the dashboard API does not currently expose a `granularity` query parameter.

A blank platform filter, invalid timezone or reversed date range returns HTTP 422. An unknown platform produces an empty result rather than combining it with another platform.

### Access and workspace isolation

The endpoint requires authentication and workspace membership through `require_workspace`.

Social accounts are loaded using the requested `workspace_id`. Posts are then loaded only for those account IDs. The endpoint also checks account ownership again before including a post in the calculation.

Data belonging to another workspace must never be included, even if it appears in a database response or test fixture.

Database or upstream loading failures return HTTP 503 with a generic dashboard analytics error.

### Post eligibility and deduplication

Only posts meeting both conditions are eligible:

- Their status is `published`.
- Their `published_at` value is a valid timestamp.

Naive timestamps are interpreted as UTC. Publication dates are converted to the requested timezone before inclusive date-range filtering.

Duplicate rows for the same post are deduplicated. Snapshot candidates from duplicate rows are merged before selecting the latest valid snapshot. Where duplicate rows conflict on platform attribution, the implementation applies its deterministic conflict-resolution rule.

Rows without a usable platform are excluded.

### Metric snapshot selection

The dashboard uses the latest valid snapshot for each eligible post. Historical snapshots are not added together.

Invalid snapshots do not contribute to totals or engagement calculations. If a newer snapshot is invalid, the latest earlier valid snapshot may be selected.

The supported metrics are:

- `views`
- `reach`
- `impressions`
- `likes`
- `comments`
- `shares`

Totals are calculated separately for each platform and metric.

Each metric total contains:

| Field | Meaning |
|---|---|
| `total` | Sum of the latest reported values for that metric. |
| `reporting_posts` | Number of posts contributing a reported value to that total. |

A metric total is `null` when no eligible post reports that metric. A genuine reported zero remains zero.

`posts_with_metrics` counts eligible published posts with at least one valid metric snapshot. It does not mean that every metric is available or that the post has a usable engagement rate.

**Database limitation:** Some metric columns are `NOT NULL` with a default of zero. At the storage boundary, an unavailable metric may therefore become indistinguishable from a genuine zero. The dashboard preserves missing-versus-zero information when the source data still contains that distinction, but cannot reconstruct information already lost during storage. This limitation must be considered when interpreting totals and reporting counts.

Reach totals are sums of per-post reach values. They are not unique audience counts and may count the same person more than once across posts.

### Engagement calculation

Engagement interactions are calculated from likes, comments and shares. Missing interaction values are treated as zero for the engagement calculation.

The denominator is selected independently for each post, using this precedence:

1. Reach
2. Impressions
3. Views

A denominator must be positive to be usable. Missing or zero denominator values are skipped in precedence order.

A post with a valid snapshot but no usable denominator may still contribute to metric totals, but it does not contribute to an engagement rate.

Rates are calculated per post. The platform-level average is the unweighted mean of eligible per-post rates, consistent with the existing posting-time analysis approach.

Engagement groups remain separated by denominator source. Reach-based, impressions-based and views-based rates must not be combined or averaged together.

No engagement rate is calculated by pooling metrics across different platforms.

### Response structure

The response contains:

- `workspace_id`
- `timezone`
- `period_start`
- `period_end`
- `granularity`
- `platform`
- `overview`
- `platforms`

The `overview` object contains workspace-level counts and coverage information:

| Field | Meaning |
|---|---|
| `status` | Overall calculation status. |
| `reason` | Reason when the overview cannot provide a normal result; otherwise `null`. |
| `published_posts` | Number of eligible published posts across the selected platforms. |
| `active_posting_days` | Number of distinct local calendar dates containing eligible published posts. |
| `total_days` | Number of days in the resolved period. |
| `posts_with_metrics` | Eligible published posts with at least one valid metric snapshot. |
| `platform_count` | Number of platforms represented in the result. |

The overview does not contain pooled views, reach, impressions, interactions or engagement rates.

Each item in `platforms` contains:

| Field | Meaning |
|---|---|
| `platform` | Normalized platform name. |
| `published_posts` | Eligible published post count for that platform. |
| `posts_with_metrics` | Posts with at least one valid metric snapshot. |
| `totals` | Separate metric totals and reporting-post counts. |
| `engagement` | Engagement status, reason, analyzed-post count and denominator-specific groups. |
| `trend` | Publication-date buckets with post counts and denominator-specific engagement groups. |

Each engagement group contains `denominator_source`, `analyzed_posts` and `average_engagement_rate`.

### Trends

Trend buckets are based on the local publication date of eligible posts, not the date on which a metric snapshot was recorded.

The current API returns weekly buckets. The internal calculation engine also supports daily buckets.

Trend buckets contain:

- `bucket_start`
- `bucket_end`
- `published_posts`
- `engagement`

Buckets with no published posts have a count of zero and an empty engagement list. They must not report a zero engagement rate when no rate was calculated.

Trend rates remain separated by denominator source and platform. Historical snapshots are not summed to create a time series.

### Empty and insufficient data

An empty or sparse workspace must return a meaningful response rather than fabricated metrics.

Examples include:

- No accounts or posts: empty platform results and an appropriate no-posts reason.
- No eligible published posts: zero published posts and an appropriate eligibility reason.
- Published posts without valid snapshots: post counts remain available, while metric coverage is zero.
- Valid snapshots without usable denominators: metric totals may be available, while engagement is marked insufficient.
- A platform with no eligible data after filtering: it must not receive fabricated totals or rates.

A missing metric total is represented as `null`, not as a fabricated zero. An empty engagement group is represented by an empty list.

### Calculation engine

The pure calculation layer is implemented in `backend/app/analytics/dashboard_overview.py`.

It supports `day` and `week` trend granularities. Daily granularity is limited to resolved periods of at most 366 days. These are calculation-layer capabilities; the current HTTP endpoint exposes weekly granularity only.

The calculation layer reuses the existing posting-habits and posting-time-analysis helpers for period resolution, timestamp parsing, snapshot validation and engagement calculations.

### Dashboard insights

The dashboard overview response also includes an `insights` object containing deterministic performance summaries.

#### Top and bottom posts

- `top_posts`: Up to five posts with the highest valid engagement rates.
- `bottom_posts`: Up to five posts with the lowest valid engagement rates.
- Posts without a valid metric snapshot or usable engagement rate are excluded.
- Each entry includes the post ID, account ID, platform, post type, publication timestamp, engagement rate, denominator source and available metric totals.
- Engagement rates are rounded to two decimal places.
- Ties are resolved using post ID for deterministic ordering.

#### Format comparison

`format_comparison` groups analyzed posts by their normalized post type.

Each format includes:
- `published_posts`: Number of eligible published posts.
- `analyzed_posts`: Number of posts with a valid engagement rate.
- `average_engagement_rate`: Mean engagement rate, rounded to two decimal places, or `null` when unavailable.

#### Account breakdown

`account_breakdown` groups the same performance summary by social account ID. Each account includes its published-post count, analyzed-post count and average engagement rate.

#### Sentiment summary

The `sentiment` object contains:
- `analyzed_feedback`: Number of feedback items with a sentiment result.
- `counts`: Number of analyzed feedback items for each sentiment label.
- `average_scores`: Average available sentiment score for each label, rounded to four decimal places.

Only the latest sentiment result for each feedback item is included. Feedback without a sentiment result is not counted.

#### Workspace isolation

Feedback is restricted to the requested workspace and its eligible posts. Sentiment results are loaded only for those workspace-scoped feedback records. Feedback belonging to another workspace or unrelated posts must not affect the dashboard summary.

#### Limitations

These insights are deterministic summaries of available database records. They do not establish causal relationships between content format and performance. Missing metric data or sentiment results are not fabricated.

## Part 4: Product and Topic Performance

### Endpoints

**Product performance**

`GET /api/v1/workspaces/{workspace_id}/analytics/products/{product_id}/performance`

Returns historical performance for published posts whose content matches a product's meaningful name, description, or keyword terms.

**Topic performance**

`GET /api/v1/workspaces/{workspace_id}/analytics/topics/{topic}/performance`

Returns historical performance for published posts whose content matches the supplied topic phrase or meaningful terms.

### Response fields

| Field | Description |
|---|---|
| `subject_type` | `product` or `topic` |
| `subject_id` | Product UUID, or `null` for a topic |
| `subject` | Product name or supplied topic |
| `sample_size` | Number of matched published posts with a valid metric snapshot |
| `status` | `ok` when at least one post qualifies; otherwise `insufficient_data` |
| `metrics` | Aggregated performance statistics |
| `attribution_method` | `content_keyword_match` |

Each metric (`views`, `reach`, `impressions`, `likes`, `comments`, and `shares`) contains:

- `mean`: Average value across qualifying posts.
- `median`: Middle value across qualifying posts.
- `total`: Sum across qualifying posts.

When no qualifying posts exist, `sample_size` is `0`, `status` is `insufficient_data`, and each metric's `mean`, `median`, and `total` is `null`.

### Data scope and aggregation

- Products are restricted to the requested workspace.
- Posts are loaded through social accounts belonging to that workspace.
- Only published posts are included.
- The latest valid metric snapshot is selected for each post.
- Posts without a valid metric snapshot do not contribute to `sample_size` or metric aggregates.
- Product matching uses meaningful terms from the product name, description, and keywords.
- Topic matching uses the supplied phrase or meaningful individual terms.
- Matching is based on post content, not a direct product-to-post database relationship.

### Errors and limitations

- `404`: Product does not exist in the requested workspace.
- `422`: Invalid product UUID or blank topic.
- `401` / `403`: Authentication or workspace authorization failure.

**Attribution limitation:** `content_keyword_match` indicates inferred content relevance only. It does not establish direct product attribution, conversions, or causation.

**Campaign limitation:** Campaign attribution and campaign-specific performance endpoints are not implemented by this part of the analytics module. No campaign relationship is assumed from the current database schema.

### Fixture

`fixtures/analytics/product_topic_performance.json` contains synthetic workspace-scoped data and expected product/topic performance responses, including workspace isolation and metric aggregation examples.

### Monitoring persistence ownership

Migration 0027 defines a service-role-only RPC that locks the post and its social
account, verifies their relationship and workspace, and inserts or compares the
snapshot in the same transaction. Reassignment must wait for the locks or be
observed before insertion. PostgreSQL execution and concurrent behavior still
require validation in a disposable database before deployment.

### Post metric history and comparison

Workspace members can use the post metric history and comparison endpoints documented in
[the platform contract](platform.md#post-metric-history-and-comparisons). Comparisons reuse
the account-level baseline calculation and require measured values on both sides. Provider
errors and historical unknown values are excluded from comparisons.
Engagement rates require measured likes, comments and shares plus a positive denominator.
A missing interaction count makes the rate unavailable; individual measured counts remain
usable. This can exclude YouTube posts when shares are not supplied by the provider.
