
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
