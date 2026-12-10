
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
