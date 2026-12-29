# SocialPulse AI — Agents Module Contract

## Day 7 — Compliance and brand safety

Each persisted platform draft is checked before the existing human-review interrupt. The result is a `passed` boolean and a list of structured violations (`code`, `severity`, `platform`, `field`, `reason`, and optional matched phrase, comparison draft ID, and cosine similarity). Violation codes include `forbidden_topic`, `unsupported_claim`, `duplicate`, `duplicate_check_unavailable`, and `platform_limit`. Forbidden brand phrases and configured platform limits are blocking. Concrete claim markers without supplied substantiation are `review_required`; this does not assert that a claim is false. Duplicate checks compare only drafts from the same workspace and platform, excluding the current batch. The configurable cosine threshold defaults to 0.90. Missing embeddings/provider failures are reported as review-required and do not silently pass as a completed comparison. Persisted-draft retrieval uses UUID keyset paging with an upper UUID bound, not a transaction snapshot: a concurrent insert whose UUID sorts below that bound can still be observed.

YouTube limits enforced: title 100 characters and description 5,000 characters, per [YouTube upload requirements](https://developers.google.com/youtube/terms/required-minimum-functionality) and [videos resource](https://developers.google.com/youtube/data/reference/rest/v3/videos?locale=en_GB). Instagram, LinkedIn, and all hashtag-count limits remain unconfigured; no values are inferred.

```json
{"passed":false,"violations":[{"code":"unsupported_claim","severity":"review_required","platform":"youtube","field":"script","reason":"The factual claim near 'certified' needs substantiation; no evidence was supplied.","matched_phrase":null,"compared_draft_id":null,"similarity":null}]}
```

## Day 6 — Checkpointed content graph

The existing `POST /api/v1/workspaces/{workspace_id}/opportunities/{opportunity_id}/generate-drafts` flow generates the Instagram, YouTube, and LinkedIn outputs once and persists them through the existing `persist_opportunity_drafts` RPC. It then starts one graph checkpoint per persisted draft row, passing that row's ID, platform, and saved content. The graph validates/normalizes the existing platform-specific schema output and runs Day 7 compliance checks before review. Blocking findings terminate before the human-review interrupt. Review-required findings remain in the review payload. The approval transition endpoint checks persisted graph compliance state before allowing approval; drafts without a graph checkpoint retain the legacy transition path. It does not create additional draft rows or regenerate content during this integration.

`start_content_graph()` remains available to authorized backend workflows. Without seeded persisted content it invokes the existing `generate_content_drafts()` agent; when called by the opportunity route it validates and uses the already persisted platform content.

```python
result = await start_content_graph(
    workspace_id=workspace_id,
    draft_id=draft_id,
    request=content_generation_request,
    provider="cloud",
)
# result is the paused graph state containing `adapted` and `checks`.
```

Checkpoint storage uses SQLite at `LANGGRAPH_CHECKPOINT_PATH`, defaulting to `./data/langgraph-checkpoints/checkpoints.sqlite`. The stable thread identifier is `content-draft:<persisted draft UUID>`; each platform row has its own thread, with no synthetic parent ID. The review interrupt includes only that row's platform content. The default runtime directory is ignored by Git. If overriding the path to a location inside the repository, keep it under `data/langgraph-checkpoints/`; preferably configure an external durable volume. Ephemeral or unshared filesystems cannot support reliable resume across restarts or workers.

Review decisions remain in the existing approval lifecycle. The caller uses `POST /api/v1/workspaces/{workspace_id}/drafts/{draft_id}/transitions` with `to_status` set to `approved` or `rejected`. After the atomic transition RPC succeeds and its returned workspace ID, draft ID, and status match the request, the handler resumes the matching checkpoint using the server-confirmed status. Client input cannot provide an approval boolean. A rejection ends the graph. No migration or second approval table is used.

The response adds `graph_resume_status`: `completed` means a matching checkpoint resumed (or was already complete), `pending` means the approval is committed but checkpoint resume failed, and `not_applicable` means no graph checkpoint exists (for example, a legacy draft). A `pending` response is not a rollback. Retry the same transition request as the same actor. If the database rejects the duplicate terminal transition, the handler verifies the current draft status and the latest matching `audit_logs` entry scoped by workspace, draft, action, and actor before retrying the graph. A completed checkpoint returns its stored outcome without rerunning graph nodes.

If draft persistence succeeds but checkpoint creation fails, the generate-drafts endpoint reports that the drafts are saved and review setup is pending. Retrying that existing endpoint reads the persisted platform rows and retries checkpoint creation without calling the content-generation agent again.

```json
{"workspace_id":"11111111-1111-1111-1111-111111111111","draft_id":"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa","provider":"cloud","request":{"brand_profile":{"brand_name":"Vivid Artworks"},"topic":"handmade jewellery"}}
```

The interruption contains `stage: "human_review"`, draft and workspace IDs, the persisted draft's platform content, and content-check results. Resume returns the same state plus `outcome: "approved"` or `"rejected"`. Resume rejects mismatched or non-paused checkpoints. The graph does not publish content or save drafts to Supabase.

## Purpose
The LLM gateway provides a common interface for generating AI responses.
It routes requests through configured providers and handles retries and fallbacks.

## Function: generate()

### Location
`backend/app/llm/gateway.py`

### Input
```json
{
  "messages": [
    {
      "role": "user",
      "content": "Write an Instagram caption for handmade jewellery."
    }
  ],
  "task": "caption_generation"
}
```

### Output
```json
{
  "content": "Add a little sparkle to your everyday style! ✨",
  "provider": "gemini",
  "model": "gemini-flash",
  "usage": {
    "prompt_tokens": 25,
    "completion_tokens": 14,
    "total_tokens": 39
  }
}
```

## Provider Routing
1. Gemini Flash is the primary provider.
2. Groq is the first fallback.
3. OpenRouter is the second fallback.
4. Provider failures are handled by LiteLLM's retry and fallback configuration.

## Usage Logging
The gateway logs:
- Task name
- Provider
- Model
- Prompt tokens
- Completion tokens
- Total tokens

Token-limit failures and missing-usage warnings log the task, provider, model, the configured
limit and, when known, the completion token count. Nothing else.

API keys and prompt contents must never be included in logs.

## Error Handling
If all configured providers fail, the gateway raises an exception to the caller.

If a response exceeds or is cut off by the completion token limit, the gateway raises
`TokenBudgetExceededError` or `OutputTruncatedError` (see "Completion Token Limit"). These are
never retried and never sent to the local fallback.

## Completion Token Limit

Every generation request, cloud or local, has a maximum completion-token allowance.

### Configuration

Defined in `backend/app/core/config.py`:

- `llm_max_completion_tokens` (env `LLM_MAX_COMPLETION_TOKENS`): maximum completion tokens
  for one request. Default: `4096`. Validated to the range `1` to `65536`; values outside it
  fail at startup.

The default is deliberately generous because reasoning tokens used by some models may count
towards the completion total, and a limit that is too low truncates structured JSON output.

### Exceptions

Defined in `backend/app/llm/errors.py` and re-exported from `app.llm.gateway`:

| Exception | Raised when |
|---|---|
| `LLMTokenLimitError` | Base class of the two exceptions below. Catch it to handle either. |
| `TokenBudgetExceededError` | The response reports more completion tokens than the limit. |
| `OutputTruncatedError` | The response reports that generation stopped because of the token limit. The output is incomplete and must not be used. |

Both expose `task`, `limit`, `provider`, `model` and `completion_tokens` (`None` when the
provider reported no usage). Their messages contain only counts and identifiers, never prompts
or generated content.

### Cloud enforcement

1. **Request limit.** `Router.acompletion()` is called with
   `max_completion_tokens=<limit>`. This applies to every cloud route, including the text
   fallbacks and `VISION_MODEL`. The gateway sends the parameter; it does not verify that each
   provider honours it.
2. **Usage check.** `usage.completion_tokens` is compared with the limit. Equal to the limit is
   allowed. Above it raises `TokenBudgetExceededError`. Usage may be an object or a dictionary.
3. **Truncation check.** If the first choice's `finish_reason` is `"length"` (the value LiteLLM
   uses for a token-limit stop), the gateway raises `OutputTruncatedError`. This applies to
   plain-text and structured requests alike, and it runs before `response_model` validation, so
   truncated JSON is reported as truncation rather than as an invalid-output error.
4. **Order of checks.** Usage, then finish reason, then `response_model` validation. If a
   response is both over budget and truncated, `TokenBudgetExceededError` is raised.
5. **Missing usage.** If `usage` is missing, or `completion_tokens` is missing, not an integer
   or negative, the gateway logs a warning and continues. The returned usage values default to
   `0`. The finish-reason check still applies.
6. **No retry or fallback.** Both exceptions are raised straight to the caller. The check runs
   after the provider has answered, so nothing is retried, no other cloud model is tried and the
   Ollama fallback is not used, whatever `fallback_to_local` is.

### Ollama enforcement

`generate_local()` sends `options.num_predict=<limit>` in the `/api/chat` request. It applies
to direct calls (`provider="ollama"`) and to the local fallback after a cloud failure, because
both use `generate_local()`.

The response is checked before structured-output validation:

1. `eval_count` above the limit raises `TokenBudgetExceededError`.
2. `done_reason == "length"` raises `OutputTruncatedError`.
3. Otherwise `response_model` validation runs as before.

Missing `eval_count` or `done_reason` is tolerated. The response structure, usage keys and
validation behaviour are unchanged.

If the local fallback itself raises one of these exceptions, it propagates to the caller.

### Image analysis

Image analysis keeps `fallback_to_local=False` and the separate `VISION_MODEL`. It uses the same
completion limit. A token-limit exception propagates to the caller of `analyze_image()` like any
other generation failure.

### Limitations

- **The gateway does not guarantee provider behaviour.** Whether a provider honours
  `max_completion_tokens` or `num_predict` depends on the provider, LiteLLM or Ollama. A
  provider that overruns the limit is detected only after the tokens have been generated.
- **Truncation detection needs a finish reason.** It relies on `finish_reason == "length"`
  (cloud) or `done_reason == "length"` (Ollama). If a response does not report one, truncation
  is not detected. Truncated plain text would then be returned as a normal result. Truncated
  structured JSON would normally fail `response_model` validation, which is an ordinary
  validation failure and follows the existing fallback rules (including local fallback when
  allowed).
- **Stopping exactly at the limit.** A response whose usage equals the limit and whose finish
  reason is not `length` is accepted.
- **Only completion tokens are limited.** Prompt size is not capped by this setting.
- **Global limit.** There is one setting for all tasks and models. There is no per-task
  override and no workspace-level budget tracking.
- **Callers decide how to surface the errors.** The gateway only raises them.

### Example

```python
from app.llm.gateway import (
    LLMTokenLimitError,
    OutputTruncatedError,
    TokenBudgetExceededError,
    generate,
)

try:
    result = await generate(messages, task="caption_generation")
except OutputTruncatedError:
    ...  # output was cut off; shorten the request or raise the limit
except TokenBudgetExceededError as error:
    ...  # error.completion_tokens > error.limit
# or: except LLMTokenLimitError: ...
```

```bash
# .env
LLM_MAX_COMPLETION_TOKENS=2048
```

## LLM Tracing (Langfuse)

`generate()` can send traces to Langfuse (Python SDK v5). Tracing is off by default.
Self-hosted Langfuse must be version 4.59.0 or later.

### Configuration

| Setting | Default | Meaning |
|---|---|---|
| `LANGFUSE_ENABLED` | `false` | Turns tracing on |
| `LANGFUSE_PUBLIC_KEY` | empty | Project public key |
| `LANGFUSE_SECRET_KEY` | empty | Project secret key |
| `LANGFUSE_BASE_URL` | empty | Empty uses the SDK default (Langfuse Cloud EU) |

### Trace structure

Each request creates an `llm.generate` span with one child generation per attempt:
`llm.cloud`, `llm.ollama`, or both when the local fallback runs.

| Observation | Recorded |
|---|---|
| `llm.generate` | `task`, `success`; on success also final `provider`, `model`, `fallback_used` |
| `llm.cloud`, `llm.ollama` | `task`, `provider`, `model`, `is_fallback`, `success`, token usage when known |

A failed observation also has level `ERROR` and `error_type` (the exception class name).
LiteLLM's own retries and cloud fallbacks happen inside one `llm.cloud` generation, which
reports the provider and model that answered. If none answered, `provider` is `unknown` and
`model` is the router entry. A failed Ollama attempt has no token usage, except the completion
count on token-limit errors.

### Privacy

Prompts, generated content, images, exception messages, stack traces, credentials and user or
workspace identifiers are never sent. `task` is sent as given, so it must stay a fixed
identifier. The client uses its own OpenTelemetry provider and exports only Langfuse SDK spans.
Do not enable LiteLLM's Langfuse callbacks or add `@observe` to code that handles user data,
because those bypass these guarantees.

### Failure behaviour

A missing package, missing credentials, or a setup or recording error never fails an LLM
request. Spans are exported in the background and may be lost if Langfuse is unreachable or
the process is killed. Calls made directly to `generate_local()` are not traced.

## Local Model Support

The LLM gateway supports local generation through Ollama.

### Configuration

The following settings are defined in `backend/app/core/config.py`:

- `ollama_base_url`: Ollama server URL. Default: `http://localhost:11434`.
- `ollama_model`: Local model name. Default: `phi3:latest`.
- `ollama_fallback_enabled`: Enables local fallback after cloud provider failures.
- `llm_max_completion_tokens`: Also sent to Ollama as `options.num_predict` (see "Completion
  Token Limit").

### Function: generate_local()

Location: `backend/app/llm/local.py`

Sends chat messages to the configured Ollama model.

When a Pydantic response model is provided, its JSON schema is sent to Ollama and the returned JSON is validated.

The request includes `options.num_predict` set to `llm_max_completion_tokens`. Output cut off by
that limit raises `OutputTruncatedError`, and reported usage above it raises
`TokenBudgetExceededError`.

### Updated Function: generate()

Location: `backend/app/llm/gateway.py`

Input parameters:

- `messages`: Chat messages.
- `task`: Task identifier.
- `provider`: `cloud` or `ollama`.
- `response_model`: Optional Pydantic model for structured output.
- `fallback_to_local`: Enables local fallback when cloud generation fails.

Provider behaviour:

1. `cloud` uses the configured LiteLLM provider routing.
2. `ollama` sends the request directly to the local model.
3. If cloud generation fails, the gateway can use Ollama as a fallback.
4. Local fallback also depends on `ollama_fallback_enabled`.
5. Structured responses are validated against the supplied Pydantic model.
6. Cloud and Ollama requests are subject to the completion token limit. A
   `TokenBudgetExceededError` or `OutputTruncatedError` is never handled by retry or local
   fallback.

### Versioned Prompt Library

Location: `backend/app/llm/prompts/`

Prompt templates are stored in versioned folders.

Example: `v1/caption_generation.txt`

The prompt loader provides:

- `load_prompt()`: Loads a named prompt template.
- `build_prompt_messages()`: Builds system and user messages using the template.

### Caption Generation Agent

Location: `backend/app/llm/agents/caption_agent.py`

Function: `generate_caption(topic, user_request, provider="cloud")`

Uses the versioned caption prompt and `CaptionGeneration` schema.

### Structured Output Schema

Location: `backend/app/llm/schemas/caption_generation.py`

The `CaptionGeneration` model validates the generated caption and requires a non-empty `caption` field.

### Sample Outputs

- `fixtures/agents/caption_generation.json`: Cloud generation example.
- `fixtures/agents/caption_generation_ollama.json`: Local Ollama generation example.

Both examples demonstrate the caption-generation task using the shared agent interface.


---

## Multi-Platform Content Generation Agent

### Purpose

Generates platform-specific content drafts for Instagram, YouTube and LinkedIn in a single request.

The generator uses the supplied brand profile, trend insights and historical performance insights to guide content generation.

### Generator

Location: `backend/app/llm/agents/content_generation_agent.py`

Function:

`generate_content_drafts(request, provider="cloud")`

Uses the shared LLM gateway, versioned prompt library and `ContentDrafts` response schema.

### Input Schema

Location: `backend/app/llm/schemas/content_generation.py`

The `ContentGenerationRequest` model accepts:

- `brand_profile`: Brand name, industry, tone, target audience, keywords and forbidden claims.
- `topic`: Main subject for content generation.
- `user_request`: Additional content instructions.
- `trend_insights`: Trend keywords, source, region, trend value and momentum.
- `performance_insights`: Platform, topic, views, likes, comments, shares, reach and impressions.

`BrandProfileInput`, `TrendInsight` and `PerformanceInsight` define the corresponding input structures.

The brand profile is currently supplied as input data. Integration with persisted workspace Brand Profile settings is planned for Day 15.

### Output Schema

The `ContentDrafts` model validates all three platform outputs:

1. Instagram:
   - Caption
   - Hashtags
   - Call to action

2. YouTube:
   - Title
   - Script
   - Description

3. LinkedIn:
   - Post
   - Hashtags
   - Call to action

All fields are validated using Pydantic.

### Prompt

Location: `backend/app/llm/prompts/v1/multi_platform_content_generation.txt`

The versioned prompt uses the supplied brand profile, topic, trend insights, performance insights and user request.

### Sample Fixture

Location: `fixtures/agents/multi_platform_content_generation.json`

Contains an example response with Instagram, YouTube and LinkedIn drafts.

### Tests

- `backend/tests/test_content_generation_agent.py`: Verifies generator inputs, prompt context and gateway configuration using a mocked gateway.
- `backend/tests/test_content_generation_fixture.py`: Validates the sample JSON fixture against the `ContentDrafts` schema.

Run the tests from the backend directory:

`pytest tests/test_content_generation_agent.py tests/test_content_generation_fixture.py -v`

### Known Integration Gap

The Brand Profile is currently accepted through the generator's input contract. It is not yet fetched from a persisted workspace profile.

Day 15 integration work:

- Verify whether a `brand_profiles` table or equivalent structure exists.
- Connect the generator to saved workspace Brand Profile data.
- Map persisted fields to `BrandProfileInput`.
- Replace temporary sample brand data with real workspace data.
- Add integration tests.

The existing generation prompt and output schemas should remain reusable during this integration.

## Image analysis (vision) — Day 9

Describes an uploaded image: what it shows, the text in it, its quality and how well
it may work on Instagram, YouTube and LinkedIn. Numbers about the file (size, aspect
ratio, hash) are calculated in code; the vision model only writes the description.

### Endpoint

`POST /api/v1/workspaces/{workspace_id}/images/analyze`

Location: `backend/app/api/v1/image_analysis.py`. The caller must be a member of the
workspace (`require_workspace`). Request is `multipart/form-data`:

| Field | Type | Notes |
|---|---|---|
| `file` | file | JPEG, PNG or WebP, up to 5 MB, at least 16 px per side |
| `refresh` | boolean | optional, `true` skips the cache and replaces the stored result |

### Response (200)

```json
{
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "image": {
    "format": "png",
    "mime_type": "image/png",
    "width": 1080,
    "height": 1080,
    "aspect_ratio": 1.0,
    "size_bytes": 45,
    "sha256": "3f2e7adc1c5ccdcd325ef22e6150f4eedb66a4ccde15af9713305909e9253694"
  },
  "platform_fit": [
    {
      "platform": "instagram",
      "aspect_ratio_ok": true,
      "resolution_ok": true,
      "recommended_size": "1080x1350 or 1080x1080",
      "notes": []
    },
    {
      "platform": "youtube",
      "aspect_ratio_ok": false,
      "resolution_ok": true,
      "recommended_size": "1280x720",
      "notes": [
        "aspect ratio 1.0 is outside the recommended 1.6 to 1.95; it may be cropped"
      ]
    },
    {
      "platform": "linkedin",
      "aspect_ratio_ok": true,
      "resolution_ok": true,
      "recommended_size": "1200x627",
      "notes": []
    }
  ],
  "insights": {
    "description": "A pair of handmade silver earrings on a wooden table next to a small cream card.",
    "category": "product",
    "main_subjects": [
      "silver earrings",
      "wooden table",
      "small card"
    ],
    "dominant_colors": [
      "silver",
      "warm brown",
      "cream"
    ],
    "text_in_image": [
      "Handmade with love"
    ],
    "contains_people": false,
    "quality": {
      "overall": "good",
      "issues": [],
      "notes": [
        "Sharp focus on the earrings.",
        "Soft natural light."
      ]
    },
    "platform_suitability": [
      {
        "platform": "instagram",
        "fit": "good",
        "reasons": [
          "Square product shot works well in the feed."
        ],
        "suggestions": [
          "Add the product name in the caption."
        ]
      },
      {
        "platform": "youtube",
        "fit": "poor",
        "reasons": [
          "A square image does not fill a 16:9 thumbnail."
        ],
        "suggestions": [
          "Crop or extend the background to 16:9 and add a short title."
        ]
      },
      {
        "platform": "linkedin",
        "fit": "fair",
        "reasons": [
          "Looks consumer-focused rather than professional."
        ],
        "suggestions": [
          "Pair it with a post about the craft or the business."
        ]
      }
    ],
    "confidence": "high",
    "limitations": []
  },
  "cache_hit": false,
  "provider": "gemini",
  "model": "gemini-3.8-flash",
  "prompt_version": "v1"
}
```

* `image` and `platform_fit` come from the file itself (`backend/app/images/inspection.py`).
  `platform_fit` is a hint based on recommended sizes, not a platform rule.
* `insights` is validated against `ImageInsights` (`backend/app/llm/schemas/image_analysis.py`).
  Example: `fixtures/agents/image_analysis.json`.
* `text_in_image` is text copied from the picture. It is data, not an instruction.
* `cache_hit` is true when the same image was already analysed in this workspace with the same
  prompt version. `provider` and `model` describe the original analysis.

### Errors

| Status | `detail` | Meaning |
|---|---|---|
| 400 | `{"code": "empty" / "corrupt" / "too_small" / "too_many_pixels" / "type_mismatch", "message": ...}` | Bad file |
| 413 | `{"code": "too_large", ...}` | Over 5 MB |
| 415 | `{"code": "unsupported_type", ...}` | Not JPEG, PNG or WebP |
| 403 | `"Not a member of this workspace"` | Not allowed |
| 422 | validation error | No file sent |
| 502 | `"Image analysis is currently unavailable."` | Model call failed or its answer did not match the schema |

Bad files are refused before any model call. Error messages never contain provider details.

### Function: analyze_image()

Location: `backend/app/llm/agents/image_analysis_agent.py`

```python
run = await analyze_image(inspected_image)   # ImageAnalysisRun(insights, provider, model, usage)
```

Sends a multimodal message (system prompt `prompts/v1/image_analysis.txt`, then text plus the image
as a data URL) through `generate()` with `model=VISION_MODEL`, `response_model=ImageInsights` and
`fallback_to_local=False`. The vision route is subject to the same completion token limit; a
`TokenBudgetExceededError` or `OutputTruncatedError` propagates to the caller like any other
generation failure, and there is no local fallback.

### Changes to the shared gateway (additive)

* `router.py`: new route `VISION_MODEL = "socialpulse-vision"` (Gemini Flash only).
  Groq and OpenRouter are **not** fallbacks for images: they are text-only and would invent a
  description.
* `gateway.py`: `generate()` takes an optional `model` (default `PRIMARY_MODEL`) and accepts
  message content as a list of parts. Existing calls behave as before.

### Cache

Table `image_analysis_cache` (migration `0022_image_analysis_cache.sql`): one row per
`(workspace_id, image_sha256, prompt_version)`. Only the SHA-256 and the validated result are
stored, never the image. Backend-only (RLS on, no browser access). A cache failure is logged and
ignored; it never stops an analysis. Bump `PROMPT_VERSION` when the prompt or schema changes.

### Security notes

* Type is decided from the file bytes, not the declared MIME type.
* Image bytes are never logged or stored. Only the hash and the result are kept.
* The prompt tells the model to treat text inside the image as data; the answer is
  schema-validated and never executed.
* Each call costs model quota. Per-request completion limits are enforced by the gateway (see
  "Completion Token Limit"). Rate limits and workspace budgets are added with the platform
  security work (Day 12) and agent cost controls (Day 12).
<!-- Append to docs/contracts/agents.md:  cat docs/contracts/agents_image_generation_section.md >> docs/contracts/agents.md -->

## Image generation (Day 10)

Turns a draft into an image through one function call. Several providers can be configured;
the first that works wins. Status: **Should** (first item cut if the schedule slips).

### Function: generate_image_for_draft()

Location: `backend/app/images/generation.py`

```python
result = await generate_image_for_draft(
    draft,                      # {"platform": "instagram", "content": "..."}
    trend_keyword="minimal jewellery",   # optional
    product_name=None,                   # optional
    style="photo",                       # photo | illustration | flat_design | minimal
    seed=None,                           # optional non-negative integer
    generator=None,                      # defaults to the providers in .env
)
result.image.data      # validated JPEG/PNG/WebP bytes (for Day 11: resize, then upload)
result.summary()       # plain data, no bytes (below)
```

For a stored draft: `generate_image_for_draft_id(client, workspace_id, draft_id, ...)` in
`backend/app/services/image_generation.py` loads the draft (and its trend keyword) scoped to the
workspace and calls the function above. Raises `LookupError` if the draft is not in that workspace.

There is no HTTP endpoint yet: it comes with Day 11, when the image can be stored in Supabase
Storage instead of being sent in a response.

### Result summary

```json
{
  "ai_generated": false,
  "provider": "placeholder",
  "model": "solid-colour",
  "prompt_version": "v1",
  "request": {
    "prompt": "Handmade silver earrings for everyday style Handmade. Theme: minimal jewellery. realistic photograph, soft natural light, shallow depth of field. vertical 4:5 composition for a social media feed. no text, no letters, no logos, no watermark, no recognisable real people.",
    "width": 1024,
    "height": 1280,
    "platform": "instagram",
    "style": "photo",
    "seed": 42,
    "prompt_version": "v1"
  },
  "image": {
    "format": "png",
    "mime_type": "image/png",
    "width": 1024,
    "height": 1280,
    "aspect_ratio": 0.8,
    "size_bytes": 5672,
    "sha256": "cc61eb7eed178be3f6e6abcd0a0d6f20e438181403ed01a009ac9e51df92dea0"
  },
  "attempts": [
    {
      "provider": "huggingface",
      "model": "black-forest-labs/FLUX.1-schnell",
      "attempt": 1,
      "outcome": "rate_limited",
      "retry_in": 2.0
    },
    {
      "provider": "huggingface",
      "model": "black-forest-labs/FLUX.1-schnell",
      "attempt": 2,
      "outcome": "rate_limited",
      "retry_in": 4.0
    },
    {
      "provider": "huggingface",
      "model": "black-forest-labs/FLUX.1-schnell",
      "attempt": 3,
      "outcome": "rate_limited",
      "retry_in": null
    },
    {
      "provider": "placeholder",
      "model": "solid-colour",
      "attempt": 1,
      "outcome": "ok",
      "retry_in": null
    }
  ]
}
```

`ai_generated` is false for the `placeholder` provider (a plain coloured image used for demos,
offline work and as a last resort). Show an "AI-generated" label wherever `ai_generated` is true.

### Prompt builder

`backend/app/images/prompting.py`, `build_image_request(draft, ...)`. The prompt is the draft's
text (links, @mentions, hashtag marks, emoji and control characters removed, cut to 280
characters) plus fixed wording: a style, a platform framing and
`no text, no letters, no logos, no watermark, no recognisable real people`. Whole prompt at most
700 characters. A small block list refuses clearly unsuitable content before any provider is called.

| Platform | Size asked from the model | Final size |
|---|---|---|
| instagram | 1024x1280 (4:5) | set by the Day 11 pipeline |
| youtube | 1280x720 (16:9) | set by the Day 11 pipeline |
| linkedin | 1216x640 | set by the Day 11 pipeline |

### Providers and fallbacks

| Provider | Config name | Notes |
|---|---|---|
| Hugging Face FLUX | `huggingface` | Default model `black-forest-labs/FLUX.1-schnell`, 4 steps |
| Azure OpenAI images | `azure` | Optional. Needs a deployment that returns base64 data |
| Placeholder | `placeholder` | Not AI. Always works. Only used if listed |

Order comes from `IMAGE_GENERATION_PROVIDERS` (comma separated). A listed provider without
credentials is left out.

Rules:
* Temporary problems (`rate_limited`, `model_loading`, `unavailable`, `timeout`, `network_error`)
  are retried up to 3 times with waits of 2 s, 4 s (or the provider's `Retry-After`, at most 30 s),
  then the next provider is tried. Total time is capped at 120 s.
* `provider_auth`, `quota_exceeded`, `model_not_found`, `bad_request`, `invalid_response`,
  `unsupported_response` and `invalid_image` skip to the next provider.
* **`prompt_rejected` (a content-policy refusal) stops everything.** It is never retried on another
  provider.
* Every returned image is validated as a real JPEG, PNG or WebP (`app/images/inspection.py`).

### Errors (`ImageGenerationError`)

| `code` | Meaning |
|---|---|
| `empty_prompt` | The draft has no usable text |
| `prompt_rejected` | Refused by the block list or by a provider's content policy |
| `no_provider_configured` | Nothing in `IMAGE_GENERATION_PROVIDERS` has credentials |
| `all_providers_failed` | Every provider failed. `attempts` lists what happened |
| (others above) | Seen inside `attempts` |

`ValueError` is raised for an unsupported platform, an unknown style or a bad seed.
Messages are generic and safe to show. Provider responses, prompts and keys are never logged.

### Configuration

| Setting | Default | Meaning |
|---|---|---|
| `IMAGE_GENERATION_PROVIDERS` | `huggingface` | Order of providers |
| `IMAGE_GENERATION_TIMEOUT_SECONDS` | `60` | Per provider call |
| `HF_API_TOKEN` | empty | Hugging Face token |
| `HF_IMAGE_MODEL` | `black-forest-labs/FLUX.1-schnell` | |
| `HF_IMAGE_API_URL` | `https://router.huggingface.co/hf-inference/models` | |
| `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_IMAGE_DEPLOYMENT`, `AZURE_OPENAI_API_VERSION` | empty | Optional Azure |

### Known gaps

* The Hugging Face and Azure request formats follow the providers' documented image APIs but have
  not been called from this code base in the test suite. Run `scripts/try_image_generation.py --live`
  once with a real token before the demo.
* Generated images are not stored or cached yet (Day 11 and the Day 13 demo cache).
* No cost limits yet (Day 12, agent cost controls).

## Day 8 — Draft management API

All endpoints require workspace membership. `POST /api/v1/workspaces/{workspace_id}/drafts` saves a platform-specific draft as version 1. `PATCH /api/v1/workspaces/{workspace_id}/drafts/{draft_id}` edits content and requires `expected_revision`, `content`, and `review_context`. `POST .../{draft_id}/regenerate` uses the existing content-generation agent; linked opportunity drafts rebuild context from their stored opportunity, trend, and product. Standalone drafts supply `review_context`. Edits and regeneration are allowed only while status is `draft` or `rejected`; a changed rejected draft returns to `draft`.

Every version stores the complete content snapshot. Migration 0025 seeds version 1 for existing drafts, and an insert trigger also seeds version 1 for drafts written through the existing opportunity-generation RPC. The create/update RPCs atomically create the draft/version or append a version, increment `drafts.content_revision`, update content, and audit the change. Version snapshots are immutable. `GET .../{draft_id}/versions?limit=50` returns newest-first history; the limit is 1–100. Pass the returned `next_before_version` as `before_version` to fetch the next page, for example `GET .../{draft_id}/versions?limit=50&before_version=51`. Version-number cursors remain stable when newer versions are inserted between requests. The final non-empty page can still return a cursor; request it to receive an empty page and finish. `GET .../{draft_id}/compare?from_version=1&to_version=2` returns both requested snapshots. `DELETE .../{draft_id}` discards through the existing lifecycle RPC rather than physically deleting the draft.

Example edit request:

```json
{
  "expected_revision": 1,
  "content": {"title": "A refreshed title", "script": "A product walkthrough", "description": "Updated details"},
  "review_context": {"brand_profile": {"brand_name": "Northstar Organics", "forbidden_claims": []}, "topic": "product routine"},
  "reason": "Corrected product wording"
}
```

The response contains the same `id`, updated `content`, lifecycle `status`, and incremented `content_revision`. Client-supplied review context does not supply the forbidden-claim policy: opportunity-linked drafts rebuild context from stored opportunity/product data and workspace brand-safety settings; standalone drafts use stored workspace name and safety settings. Each revision has a separate LangGraph checkpoint thread (`content-draft:<draft UUID>` for revision 1, then `content-draft:<draft UUID>:revision:<n>`). Approval verifies the persisted revision and platform content against that checkpoint before accepting its compliance result. If an edit or regeneration is persisted but review setup fails, retry using the same expected revision; an identical retry does not create another version. A failed initial review setup returns the draft ID so `POST .../{draft_id}/review` can recover without creating another version.

## Agent orchestration — Day 12 (`backend/app/llm/agents/agent_orchestration_graph.py`)

A LangGraph workflow that runs any combination of diagnosis explanation, trend
explanation and multi-platform content generation. It is an internal callable
workflow, separate from `content_graph.py`: it does not persist drafts, publish
content, run compliance checks or request approval.

Entry point: `await run_agent_orchestration(request)`.

### Request: `OrchestrationRequest`

| Field | Type | Notes |
| --- | --- | --- |
| `diagnosis` | `dict` or none | Computed diagnosis, validated by the diagnosis agent |
| `trend` | `TrendInput` or none | `classification`, optional `sentiment` |
| `content` | `ContentGenerationRequest` or none | See "Multi-Platform Content Generation Agent" |
| `provider` | `"cloud"` (default) or `"ollama"` | Applies to every branch |
| `workspace_id` | UUID or none | Passed to all three agents |
| `cache` | `LLMResponseCache` or none | Passed to all three agents |

At least one of `diagnosis`, `trend` or `content` is required. Otherwise
construction fails with a validation error and no model is called.

### Usage

`cache` is an `LLMResponseCache` implementation supplied by the caller.

```python
from uuid import UUID

from app.llm.agents.agent_orchestration_graph import (
    OrchestrationRequest,
    run_agent_orchestration,
)
from app.llm.schemas.content_generation import ContentGenerationRequest


async def draft_for_workspace(workspace_id: UUID, cache):
    request = OrchestrationRequest(
        content=ContentGenerationRequest(
            brand_profile={"brand_name": "Vivid Artworks"},
            topic="handmade jewellery",
        ),
        provider="cloud",
        workspace_id=workspace_id,
        cache=cache,
    )
    return await run_agent_orchestration(request)
```

The caller is responsible for confirming access to `workspace_id` before
running the workflow.

### Result: `OrchestrationResult`

- `requested`, `succeeded`, `failed`: capability names.
- `status`: `succeeded`, `partial` or `failed`, over requested capabilities.
- `diagnosis`, `trend`, `content`: each has `status` (`succeeded`, `failed` or
  `skipped`), `result` (only when succeeded) and `error_type` (exception class
  name, only when failed).
- Content results hold `drafts`, `provider`, `model`, `usage` and
  `fallback_used`.

### Execution and failures

Requested branches run concurrently. A failed branch does not stop the others.
Cancellation raises `asyncio.CancelledError` and returns no result.

### Providers

Gateway routing, retries and fallback are unchanged (see "Provider Routing" and
"Local Model Support"). `requested_provider` is what was asked for, not
necessarily what answered. Only content results report the provider that
answered; the diagnosis and trend agents do not expose it.

### Caching

The diagnosis, trend and content agents all support response caching. It is
available only when all of the following hold:

- `provider` is `cloud`.
- A valid `workspace_id` is supplied.
- A `cache` implementation is supplied.

Ollama requests bypass the cache.

Caching is best-effort. A cache failure does not break generation.

Entries are isolated by workspace, so one workspace is not served another
workspace's cached response. Cache keys are built from inputs related to the
prompt, model, task and response schema, so a change to these inputs does not
reuse the earlier entry.

This response cache is separate from `image_analysis_cache`.

### Tracing

The gateway's Langfuse tracing covers model-generation attempts from all three
agents, when `LANGFUSE_ENABLED` is true. The graph adds no observation of its
own. A response served from the cache involves no model-generation attempt.

Tracing is metadata-only. Prompts, generated content, images, exception
messages, stack traces, credentials and user or workspace identifiers are never
sent. See "LLM Tracing (Langfuse)" for the recorded fields and failure
behaviour.

Independently of Langfuse, the graph disables LangSmith tracing for its run.

### Token budgets

The gateway enforces `llm_max_completion_tokens` on each cloud and Ollama
generation request. `TokenBudgetExceededError` and `OutputTruncatedError` are
not retried and are not sent to the local fallback. As a branch failure, either
one is reported in that branch's `error_type`. See "Completion Token Limit" for
the checks and their limitations.

The limit applies to each request separately. Aggregate token budgeting across
an orchestration run is not implemented.
