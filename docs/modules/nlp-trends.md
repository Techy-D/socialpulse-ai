# NLP Trends Module

## Purpose

Collect keyword trend signals, preserve collection status, and provide a foundation for trend momentum classification.

## Current Data Flow

1. A caller submits a keyword to `TrendCollector`.
2. The collector requests Google Trends or YouTube search data.
3. Successful responses are cached in memory.
4. Failed requests can return caller-provided seeded fallback data.
5. Collection status can be persisted as a keyword-level record using the injected Supabase client.

## Main Implementation Files

| File | Responsibility |
|---|---|
| `backend/app/nlp/trend_collectors.py` | Google Trends and YouTube search collection |
| `backend/app/nlp/trend_persistence.py` | Keyword-level collection status persistence |
| `backend/tests/test_trend_collectors.py` | Collector tests |
| `backend/tests/test_trend_persistence.py` | Mocked persistence tests |

## Data Sources

### Google Trends

Uses `pytrends` to collect interest-over-time observations.

Important output fields:
- `timestamp`
- `interest`

### YouTube Search

Uses the YouTube Data API search endpoint.

Results are ordered by view count. This is a search result collection, not an official YouTube Trending feed.

Important output fields:
- `video_id`
- `title`
- `channel`
- `published_at`
- `url`

## Collection Status

Each collection includes:
- `source`
- `query`
- `checked_at`
- `status`
- `fallback_used`
- `cache_hit`
- `data`

Status values:
- `checked`: provider returned successfully.
- `failed`: provider request failed.

The collector uses an in-memory TTL cache, with a default TTL of 900 seconds. Failed results are not cached.

## Persistence

The `persist_trend_status` function inserts keyword-level status information into the Supabase `trends` table.

It requires an injected client and an explicit workspace ID.

The current database schema does not preserve individual historical Google Trends observation timestamps. YouTube video metadata is also not stored in the numeric trend-value field.

No live database writes should be performed until project-lead approval and an approved workspace are available. Persistence tests use mocks.

## Database Table

Table: `public.trends`

Relevant fields:
- `id`
- `workspace_id`
- `keyword`
- `source`
- `region`
- `trend_value`
- `momentum`
- `source_status`
- `checked_at`

Allowed momentum values:
- `emerging`
- `growing`
- `stable`
- `declining`

The persistence function does not currently calculate or populate momentum.

## Fixtures

- `fixtures/nlp/trend_collectors_sample.json`
- `fixtures/nlp/trend_persistence_sample.json`

Fixtures are seeded examples, not live database records.

## Configuration

- Install dependencies from `backend/requirements.txt`.
- Google Trends uses `pytrends`.
- YouTube search requires `YOUTUBE_API_KEY`.

## How to Test

Run from the repository root in PowerShell:

```powershell
$env:PYTHONPATH="backend"

pytest backend\tests\test_trend_collectors.py -q
pytest backend\tests\test_trend_persistence.py -q

python -m json.tool fixtures\nlp\trend_collectors_sample.json > $null
python -m json.tool fixtures\nlp\trend_persistence_sample.json > $null
```

## Known Gaps

1. YouTube collection uses search results, not the official Trending feed.
2. Google Trends observation timestamps are not stored in the current trends table.
3. YouTube video metadata is not persisted in the trends table.
4. Momentum classification is a separate implementation task.
5. The cache is in-memory and is not shared across workers.
6. Live persistence is pending project-lead approval and an approved workspace.
