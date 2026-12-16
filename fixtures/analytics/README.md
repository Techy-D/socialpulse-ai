# Analytics fixtures

All data in this directory is **synthetic**. It is not real customer data. IDs, timestamps and metric values were made up for these examples and are deterministic.

The fixtures cover the analytics endpoints and their expected behavior. Each fixture describes a scenario, its input data and, where applicable, the expected response.

## Existing fixture format

The habits and strategy fixtures use this structure:

| Key | Content |
|---|---|
| `description` | What the scenario demonstrates. |
| `request` | HTTP method, path, placeholder `workspace_id` and query parameters. An omitted parameter uses its default (`timezone=Asia/Kolkata`, `min_sample_size=3`). |
| `database.social_accounts` | Account rows returned for the workspace (`id`, `platform`). |
| `database.posts` | Post rows returned by the endpoint, including nested `post_metrics` snapshots. |
| `expected_response` | Expected JSON response for the request and fixture data. |

## Habits and posting-time fixtures

These fixtures are used for `GET /api/v1/workspaces/{workspace_id}/analytics/habits`.

| File | Scenario |
|---|---|
| `posting_time_sufficient.json` | Three platforms, several content types and two snapshots per post. Instagram and YouTube receive recommendations; LinkedIn is below the minimum sample size. One Instagram post forms a separate `views` denominator group. |
| `posting_time_insufficient.json` | No platform can be recommended: YouTube has no snapshots, Instagram has no positive denominator, and TikTok has too few posts. |
| `no_published_posts.json` | Only draft and scheduled posts are present. The result reports `no_eligible_posts`. |

## Strategy fixtures

These fixtures are used for `GET /api/v1/workspaces/{workspace_id}/analytics/strategy`.

| File | Scenario |
|---|---|
| `strategy_sufficient.json` | Strategy analysis with two strengths, one weakness and four ranked actions supported by evidence. Explanation generation succeeds (`explanation_status: ok`). |
| `strategy_explanation_unavailable.json` | The same analysis data is used, but explanation generation fails. The analysis remains available, `explanation_status` is `unavailable`, and `explanation` is `null`. |

The strategy endpoint calls an LLM. Mock `generate_strategy_explanation` when using these fixtures:
- For the success case, return `expected_response.explanation` as a `StrategyExplanation`.
- For the unavailable case, raise an exception.

The explanation text is illustrative; real model wording may differ.

## Dashboard overview fixture

`dashboard_supabase_workspace.json` is used by `backend/tests/test_dashboard_api.py` for:

`GET /api/v1/workspaces/{workspace_id}/dashboard/overview`

Unlike the older habits and strategy fixtures, this file uses a direct structure:

| Key | Content |
|---|---|
| `workspace_id` | Main synthetic workspace ID used by the dashboard tests. |
| `other_workspace_id` | A second synthetic workspace used to test workspace isolation. |
| `social_accounts` | Synthetic social account rows, including accounts belonging to both workspaces. |
| `posts` | Synthetic post rows with nested `post_metrics` snapshots. |

The fixture covers:

- Instagram and LinkedIn accounts in the requested workspace.
- An account and post belonging to another workspace, which must never appear in the requested workspace's results.
- Published, draft, scheduled, undated and out-of-period posts.
- Multiple metric snapshots for a post, including a newer invalid snapshot.
- Duplicate rows for a post, requiring deduplication and snapshot merging.
- Genuine zero values, missing metrics, invalid snapshots and posts without metrics.
- Inclusive local-date filtering and weekly trend buckets.
- Separate platform totals and engagement groups.

Metric snapshot timestamps use the database field `recorded_at`.

The fixture is deterministic and contains no real customer information, credentials or tokens.

## Reading the contracts

See `docs/contracts/analytics.md` for:
- Habits and posting-time field meanings.
- Strategy analysis and explanation behavior.
- Account performance baselines and post diagnosis.
- Dashboard overview response fields, aggregation rules and limitations.

The strategy implementation is defined in `backend/app/analytics/strategy_analysis.py` and `backend/app/llm/schemas/strategy_explanation.py`.

## Product and topic performance fixtures

### `product_topic_performance.json`

Provides synthetic data and expected responses for product and topic historical performance analytics.

Covers:
- Product performance inferred from post content matching.
- Topic performance inferred from matching topic phrases or meaningful terms.
- Workspace isolation through social account ownership.
- Published posts with valid metric snapshots.
- Latest valid metric snapshot selection.
- Mean, median, and total values for views, reach, impressions, likes, comments, and shares.

The fixture includes expected responses for:
- `GET /api/v1/workspaces/{workspace_id}/analytics/products/{product_id}/performance`
- `GET /api/v1/workspaces/{workspace_id}/analytics/topics/{topic}/performance`

**Attribution limitation:** Product and topic attribution currently uses content keyword matching. It does not represent a direct product-to-post or campaign relationship, nor does it establish conversions or causation.

Campaign attribution is not included in this fixture.
