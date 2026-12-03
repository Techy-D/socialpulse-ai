# SocialPulse AI – Supabase Database Mapping

## 1. Overview

The Supabase `public` schema contains 12 tables:

1. workspaces
2. workspace_members
3. users
4. social_accounts
5. posts
6. post_metrics
7. feedback
8. sentiment_results
9. trends
10. drafts
11. products
12. trend_product_matches

This document records the existing database structure for the DSV database loader task.

---

## 2. Table Structure and Columns

### 2.1 workspaces

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| name | text | NO | — |
| owner_id | uuid | NO | — |
| created_at | timestamptz | NO | now() |

### 2.2 workspace_members

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| workspace_id | uuid | NO | — |
| user_id | uuid | NO | — |
| role | text | NO | 'member' |
| joined_at | timestamptz | NO | now() |

### 2.3 users

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | — |
| email | text | NO | — |
| full_name | text | YES | — |
| created_at | timestamptz | NO | now() |

### 2.4 social_accounts

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| workspace_id | uuid | NO | — |
| platform | text | NO | — |
| account_name | text | NO | — |
| platform_account_id | text | YES | — |
| created_at | timestamptz | NO | now() |

### 2.5 posts

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| social_account_id | uuid | NO | — |
| content | text | NO | — |
| post_type | text | YES | — |
| status | text | YES | 'draft' |
| published_at | timestamptz | YES | — |
| created_at | timestamptz | NO | now() |

### 2.6 post_metrics

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| post_id | uuid | NO | — |
| views | bigint | NO | 0 |
| likes | bigint | NO | 0 |
| comments | bigint | NO | 0 |
| shares | bigint | NO | 0 |
| reach | bigint | NO | 0 |
| impressions | bigint | NO | 0 |
| recorded_at | timestamptz | NO | now() |

### 2.7 feedback

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| workspace_id | uuid | NO | — |
| post_id | uuid | YES | — |
| source_platform | text | NO | — |
| external_feedback_id | text | YES | — |
| author_name | text | YES | — |
| content | text | NO | — |
| feedback_created_at | timestamptz | YES | — |
| collected_at | timestamptz | NO | now() |

### 2.8 sentiment_results

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| feedback_id | uuid | NO | — |
| sentiment_label | text | NO | — |
| sentiment_score | numeric | YES | — |
| language | text | YES | — |
| model_name | text | NO | — |
| analyzed_at | timestamptz | NO | now() |

### 2.9 trends

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| workspace_id | uuid | YES | — |
| keyword | text | NO | — |
| source | text | NO | — |
| region | text | YES | — |
| trend_value | numeric | YES | — |
| momentum | text | YES | — |
| source_status | text | YES | 'checked' |
| checked_at | timestamptz | NO | now() |

### 2.10 drafts

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| workspace_id | uuid | NO | — |
| social_account_id | uuid | YES | — |
| trend_id | uuid | YES | — |
| created_by | uuid | YES | — |
| platform | text | NO | — |
| content | text | NO | — |
| status | text | NO | 'draft' |
| created_at | timestamptz | NO | now() |
| updated_at | timestamptz | NO | now() |

### 2.11 products

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| workspace_id | uuid | NO | — |
| name | text | NO | — |
| description | text | YES | — |
| category | text | YES | — |
| keywords | ARRAY | NO | '{}'::text[] |
| created_at | timestamptz | NO | now() |
| updated_at | timestamptz | NO | now() |

### 2.12 trend_product_matches

| Column | Data Type | Nullable | Default |
|---|---|---|---|
| id | uuid | NO | gen_random_uuid() |
| workspace_id | uuid | NO | — |
| trend_id | uuid | NO | — |
| product_id | uuid | NO | — |
| match_score | numeric | YES | — |
| match_reason | text | YES | — |
| created_at | timestamptz | NO | now() |

---

## 3. Primary Keys

| Table | Primary Key |
|---|---|
| workspaces | id |
| workspace_members | workspace_id, user_id |
| users | id |
| social_accounts | id |
| posts | id |
| post_metrics | id |
| feedback | id |
| sentiment_results | id |
| trends | id |
| drafts | id |
| products | id |
| trend_product_matches | id |

---

## 4. Foreign Key Relationships

| Table | Column | References |
|---|---|---|
| workspaces | owner_id | users.id |
| workspace_members | workspace_id | workspaces.id |
| workspace_members | user_id | users.id |
| social_accounts | workspace_id | workspaces.id |
| posts | social_account_id | social_accounts.id |
| post_metrics | post_id | posts.id |
| feedback | workspace_id | workspaces.id |
| feedback | post_id | posts.id |
| sentiment_results | feedback_id | feedback.id |
| trends | workspace_id | workspaces.id |
| drafts | workspace_id | workspaces.id |
| drafts | social_account_id | social_accounts.id |
| drafts | trend_id | trends.id |
| drafts | created_by | users.id |
| products | workspace_id | workspaces.id |
| trend_product_matches | workspace_id | workspaces.id |

### Composite Foreign Keys

The `trend_product_matches` table also has two composite foreign keys:

- `(product_id, workspace_id)` references `products(id, workspace_id)`.
- `(trend_id, workspace_id)` references `trends(id, workspace_id)`.

These constraints ensure that a trend and product match belong to the same workspace.

---

## 5. Unique Constraints

| Table | Unique Columns |
|---|---|
| post_metrics | post_id, recorded_at |
| products | id, workspace_id |
| social_accounts | workspace_id, platform, platform_account_id |
| trends | id, workspace_id |
| trend_product_matches | workspace_id, trend_id, product_id |

These constraints are important when implementing duplicate prevention and upsert operations.

---

## 6. Important Database Relationships and Loader Notes

1. A workspace can have multiple social accounts.
2. A social account can have multiple posts.
3. Each post can have multiple metric records over time.
4. Feedback can optionally be linked to a post.
5. Each sentiment result references a feedback record.
6. Trends can optionally belong to a workspace.
7. Products belong to a workspace.
8. Trend-product matches connect trends and products within the same workspace.
9. Drafts can reference a workspace, social account, trend, and user.
10. The `posts` table does not contain a `workspace_id` column. Its workspace relationship is reached through `social_accounts`.
11. Post metrics are stored separately in `post_metrics`.
12. The `comments` column in `post_metrics` is a numeric metric. No separate `comments` table was found in the public table inventory.
13. The `workspace_members` table uses a composite primary key: `(workspace_id, user_id)`.

---

## 7. Row Level Security (RLS)

RLS was enabled on the following 11 application tables:

- workspaces
- workspace_members
- social_accounts
- posts
- post_metrics
- feedback
- sentiment_results
- trends
- drafts
- products
- trend_product_matches

The policy inspection query returned no rows for these 11 tables.

### Security observations

- RLS is enabled on the 11 inspected application tables.
- No policies were returned for those tables by the policy inspection query.
- RLS settings and policies for `public.users` still need to be checked.
- RLS should not be disabled or modified without approval from the project lead.
- The approved database connection method and credentials must be confirmed before implementing the loader.

---

## 8. Pending Confirmations

- [ ] Confirm RLS policy configuration with MAV.
- [ ] Inspect RLS settings for `public.users`.
- [ ] Confirm the approved demo workspace ID.
- [ ] Confirm whether the loader should use existing users only.
- [ ] Confirm whether the demo dataset includes feedback and sentiment results.
- [ ] Confirm the approved secure connection method for the Python loader.

---
