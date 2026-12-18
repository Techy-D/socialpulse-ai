
# SocialPulse AI — Agents Module Contract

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

API keys and prompt contents must never be included in logs.

## Error Handling
If all configured providers fail, the gateway raises an exception to the caller.

## Local Model Support

The LLM gateway supports local generation through Ollama.

### Configuration

The following settings are defined in `backend/app/core/config.py`:

- `ollama_base_url`: Ollama server URL. Default: `http://localhost:11434`.
- `ollama_model`: Local model name. Default: `phi3:latest`.
- `ollama_fallback_enabled`: Enables local fallback after cloud provider failures.

### Function: generate_local()

Location: `backend/app/llm/local.py`

Sends chat messages to the configured Ollama model.

When a Pydantic response model is provided, its JSON schema is sent to Ollama and the returned JSON is validated.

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
`fallback_to_local=False`.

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
* Each call costs model quota. Rate limits and budgets are added with the platform security
  work (Day 12) and agent cost controls (Day 12).
