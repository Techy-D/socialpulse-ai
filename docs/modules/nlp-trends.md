# NLP Trends Module

## Day 5 — Feedback Intent Handoff

Day 5 adds an intent classifier independent of the sentiment pipeline. The operator-started backfill requires exactly one of `--workspace-id <uuid>` or `--all-workspaces`; it selects feedback within that scope and also reads the full feedback inventory to distinguish true orphan result references from records in other workspaces. It reads sentiment and intent result metadata for skip, completeness, and read-back verification; sentiment language is used only for routing. The backfill classifies missing intent rows and never changes sentiment records. Supported metadata is English (`en`), Hindi (`hi`), and Marathi (`mr`); unresolved language, provider errors, and LLM abstentions are reported explicitly.

| File | Responsibility |
|---|---|
| `backend/app/nlp/feedback_intent_classifier.py` | Rule-first six-label classifier and structured gateway routing |
| `backend/app/nlp/feedback_intent_repository.py` | Paginated inventory reads, intent upsert, and audit inputs |
| `backend/app/nlp/feedback_intent_service.py` | Bounded backfill, safe reruns, and database read-back verification |
| `scripts/backfill_feedback_intent.py` | Operator CLI; exits nonzero on incomplete verification |
| `supabase/migrations/0016_feedback_intent_results.sql` | Separate intent storage and read-only member RLS |

Apply migration 0016 through the approved deployment workflow before running `python scripts/backfill_feedback_intent.py --workspace-id <uuid>` or explicitly authorizing `--all-workspaces`. The command supports `--limit` (positive total selected-row cap across pages), `--page-size`, `--batch-size` (1–100), `--concurrency`, `--request-timeout`, `--provider-retries`, and `--provider`. Ollama defaults to one concurrent classification, a 600-second request timeout, and one retry for transient connection or server errors; timeouts are not retried. A limited run reports pilot-scope verification and does not claim full-scope completion. Repository scans use keyset cursors and captured upper ID/collection-time bounds; they are not transaction snapshots. Deletes or edits during a run can change observed rows, and late commits or backdated collection times can fall within the bounds. Tests use mock repositories and injected generators; no live provider or database access is needed.

Known gaps: language detection is not provided; records with missing or unsupported language metadata remain unresolved. Ambiguous production comments require a configured provider. Human review and classifier quality evaluation are separate follow-up work.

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


## Day 8 — Trend Classification Engine

### Overview

The Day 8 implementation adds a deterministic time-series classification layer on top of the existing Day 7 trend collectors.

It converts Google Trends observations into:
- Momentum classification.
- Growth and decline indicators.
- Data-quality warnings.
- Qualitative confidence labels.
- A structured, serializable classification result.

The implementation is deliberately separated from collection and persistence.

### Architecture

```text
TrendCollector
     |
     v
Google Trends collection response
     |
     v
trend_classifier.py
     |
     +---- Source and status validation
     |
     v
trend_analysis.py
     |
     +---- Timestamp validation
     +---- UTC normalization
     +---- Duplicate resolution
     +---- Chronological sorting
     +---- Indicator calculation
     |
     v
trend_rules.py
     |
     +---- Emerging
     +---- Growing
     +---- Stable
     +---- Declining
     +---- Insufficient data
     |
     v
TrendClassification
     |
     v
JSON-compatible result via to_dict()
```

### Implementation files

| File | Responsibility |
|---|---|
| `backend/app/nlp/trend_models.py` | Immutable data models and result serialization |
| `backend/app/nlp/trend_analysis.py` | Input validation, normalization, and mathematical indicators |
| `backend/app/nlp/trend_rules.py` | Classification thresholds and decision rules |
| `backend/app/nlp/trend_classifier.py` | Public interface, collection validation, and result assembly |
| `backend/tests/test_trend_classifier.py` | Automated classifier tests |

### How to use

```python
from app.nlp.trend_classifier import classify_trend

collection = {
    "source": "google_trends",
    "query": "artificial intelligence",
    "status": "checked",
    "fallback_used": False,
    "cache_hit": False,
    "data": [
        {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "interest": 20,
        },
        {
            "timestamp": "2026-01-08T00:00:00+00:00",
            "interest": 25,
        },
        {
            "timestamp": "2026-01-15T00:00:00+00:00",
            "interest": 40,
        },
        {
            "timestamp": "2026-01-22T00:00:00+00:00",
            "interest": 55,
        },
    ],
}

result = classify_trend(collection)

print(result.momentum)
print(result.indicators.absolute_change)
print(result.to_dict())
```

The example is illustrative synthetic input. The classifier does not make an API request.

### Classification interpretation

| Momentum | Interpretation |
|---|---|
| `emerging` | Relatively low initial interest followed by a substantial increase |
| `growing` | Meaningful positive change |
| `stable` | Sufficient data without meaningful directional change |
| `declining` | Meaningful negative change |
| `insufficient_data` | Too few observations or unavailable required indicators |

### Data-quality handling

The classifier distinguishes between live observations and seeded fallback observations.

A failed collection without fallback data returns an insufficient-data classification with failed quality status.

A failed collection with usable fallback observations can still be classified, but:
- `fallback_used` remains true.
- Quality status is `seeded_fallback`.
- Confidence is `low`.
- A warning identifies the fallback source.

Invalid observation data produces an insufficient-data result with a validation warning rather than an unhandled validation exception.

### Indicators

The engine calculates:
- Early comparison-window average.
- Recent comparison-window average.
- Absolute change.
- Percentage change where the initial average is nonzero.
- Population standard deviation.
- Direction.
- Observation count and time boundaries.

A zero initial average is handled separately to avoid division by zero.

### Confidence interpretation

Confidence labels are heuristic quality indicators:

- `high`: at least 12 observations, volatility at most 25, and no fallback.
- `moderate`: at least 8 observations and no fallback.
- `low`: sufficient observations without meeting the higher thresholds, or any fallback-based classification.
- `unavailable`: insufficient observations.

These labels are not statistical confidence intervals.

### Fixtures

The following synthetic fixtures are available:

| Fixture | Purpose |
|---|---|
| `trend_classification_sample.json` | Representative growing-series collector response |
| `trend_classification_scenarios.json` | Expected momentum outcomes |
| `trend_classification_edge_cases.json` | Validation and data-quality scenarios |
| `trend_classification_expected.json` | Result contract and expected interpretations |

### How to test

Run from the repository root in CMD:

```cmd
set PYTHONPATH=backend

pytest backend\tests\test_trend_classifier.py -q

ruff check backend\app\nlp backend\tests\test_trend_classifier.py

python -m json.tool fixtures\nlp\trend_classification_sample.json > NUL
python -m json.tool fixtures\nlp\trend_classification_scenarios.json > NUL
python -m json.tool fixtures\nlp\trend_classification_edge_cases.json > NUL
python -m json.tool fixtures\nlp\trend_classification_expected.json > NUL
```

### Integration boundaries

The classifier currently consumes the collector response format but does not invoke `TrendCollector` internally.

It does not:
- Persist classifications.
- Write to Supabase.
- Modify the existing trends schema.
- Treat YouTube search results as time-series observations.
- Perform scheduled collection.
- Predict future interest.

The existing persistence function remains responsible for keyword-level collection status only.

### Known gaps and future work

1. Evaluate classification thresholds against a larger representative dataset.
2. Add fixture-driven tests that load the scenario JSON directly.
3. Consider interval-aware resampling if future sources provide irregular time series.
4. Evaluate additional trend-quality measures before introducing statistical confidence.
5. Design historical observation persistence separately, with an approved database contract.
6. Integrate classification into a higher-level API or scheduled workflow only after its interface and operational requirements are approved.
