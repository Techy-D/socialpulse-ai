# Analytics fixtures

All data in this directory is **synthetic**. It is not real customer data. IDs, timestamps and metric values were made up for these examples and are deterministic.

Each file describes one scenario for `GET /api/v1/workspaces/{workspace_id}/analytics/habits`:

| Key | Content |
|---|---|
| `description` | What the scenario shows. |
| `request` | Method, path, placeholder `workspace_id` and query parameters. An omitted parameter uses its default (`timezone=Asia/Kolkata`, `min_sample_size=3`). |
| `database.social_accounts` | Rows as read by the endpoint (`id`, `platform`). |
| `database.posts` | Rows as read by the endpoint, with nested `post_metrics` snapshots. |
| `expected_response` | The JSON the endpoint returns for this request and data. |

| File | Scenario |
|---|---|
| `posting_time_sufficient.json` | Three platforms, several content types, two snapshots per post. Instagram and YouTube get recommendations; LinkedIn is below the minimum sample size; one Instagram post forms a separate `views` group. |
| `posting_time_insufficient.json` | No platform can be recommended: no snapshots (YouTube), no positive denominator (Instagram), too few posts (TikTok). |
| `no_published_posts.json` | Only draft and scheduled posts; reason `no_eligible_posts`. |

See `docs/contracts/analytics.md` for the field meanings.
