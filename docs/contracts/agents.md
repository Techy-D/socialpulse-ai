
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
