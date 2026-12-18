# Agents & Content module

Steward: SSB. Day 9 block (vision analysis) taken over by MAV.
This note did not exist before Day 9. It describes what the repository contains; update it at the
end of each block.

## Purpose

Shared LLM access (cloud with fallbacks, local fallback), versioned prompts, schema-checked
outputs, and the agents built on them: captions, multi-platform drafts, strategy explanations and
(Day 9) image analysis.

## Data flow

1. An agent builds messages from a versioned prompt (`backend/app/llm/prompts/v1/*.txt`).
2. `generate()` (`backend/app/llm/gateway.py`) sends them through the LiteLLM router
   (`router.py`): Gemini first, then Groq, then OpenRouter. Optional local fallback to Ollama
   (`local.py`).
3. The answer is validated against a Pydantic schema (`backend/app/llm/schemas/*.py`).
4. Usage (provider, model, token counts) is logged. Prompts and keys are never logged.

Image analysis (Day 9): upload -> `app/images/inspection.py` (validate, facts) ->
`app/services/image_analysis.py` (cache lookup) -> `image_analysis_agent.analyze_image()` on the
`VISION_MODEL` route -> schema check -> cache -> response.

## Files

| Area | Files |
|---|---|
| Gateway | `llm/gateway.py`, `llm/router.py`, `llm/local.py` |
| Prompts | `llm/prompts/loader.py`, `llm/prompts/v1/{caption_generation, multi_platform_content_generation, strategy_explanation, image_analysis}.txt` |
| Schemas | `llm/schemas/{caption_generation, content_generation, strategy_explanation, image_analysis}.py` |
| Agents | `llm/agents/{caption_agent, content_generation_agent, strategy_agent, image_analysis_agent}.py` |
| Images | `images/inspection.py` (Day 11 adds the Pillow/OpenCV processing here) |
| Services | `services/image_analysis.py`, `services/image_analysis_cache.py` |
| Endpoint | `api/v1/image_analysis.py` |

## Tables

`image_analysis_cache` (backend-only). Drafts, trends and the other tables are documented in
`docs/database-mapping.md`.

## How to test

```bash
cd backend
pytest tests/test_llm_gateway.py tests/test_prompt_loader.py tests/test_caption_agent.py \
       tests/test_content_generation_agent.py tests/test_content_generation_fixture.py \
       tests/test_llm_structured_output.py tests/test_llm_local_fallback.py
pytest tests/test_image_inspection.py tests/test_image_analysis_service.py \
       tests/test_image_analysis_schema.py tests/test_image_analysis_agent.py \
       tests/test_image_analysis_api.py
```

No test calls a real provider.

## Known gaps

* No draft management API yet (Day 8: save, edit, regenerate, version, compare, delete).
* No LangGraph content graph or compliance checker in the repository yet.
* The vision route has no fallback provider (by design, see the contract).
* Image analysis has not been run against the live Gemini API in the test suite; do one manual
  check with a real key before the demo.
* Platform size guidance in `images/inspection.py` is a hint and should be re-checked against the
  platforms' current documentation.
