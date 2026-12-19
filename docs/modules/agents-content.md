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

## Day 6 — Checkpointed content review graph

The existing opportunity `generate-drafts` API calls the existing content-generation agent once and persists its three platform-specific rows through `persist_opportunity_drafts`. It then calls `app.agents.content_graph.start_content_graph()` once per persisted row, using the returned draft UUID as the checkpoint identity and seeding the graph with that row's platform and stored content. The graph validates/normalizes the platform-specific schema, checks brand forbidden-claim phrases, and interrupts at human review. This avoids additional LLM calls and keeps one-to-one draft/checkpoint mapping. `resume_content_graph()` resumes only after the existing draft-transition RPC confirms the requested terminal status.

Checkpoints use `AsyncSqliteSaver` at `LANGGRAPH_CHECKPOINT_PATH` (default `./data/langgraph-checkpoints/checkpoints.sqlite`). The stable thread ID is `content-draft:<persisted draft UUID>`. The transition API verifies the RPC result's workspace, draft, and status before resuming. Rejection terminates the graph. The graph does not publish or persist draft records.

The transition response includes `graph_resume_status`. If approval/rejection committed but graph resume failed, it returns `pending` without implying rollback. The same actor can retry the same transition request; after a duplicate-transition conflict, the handler verifies the current draft row and latest matching audit entry, then resumes the graph. Completed checkpoints are idempotent. If checkpoint creation fails after draft persistence, retry the existing generate-drafts request; existing rows are reused and are not regenerated.

The SQLite file must live on a durable persistent volume. The default `data/langgraph-checkpoints/` directory is Git-ignored; if `LANGGRAPH_CHECKPOINT_PATH` points inside the repository, keep it under that directory. Ephemeral disks lose checkpoints on restart. Same-thread graph calls are serialized within one runtime; multiple processes still require external coordination or a single-writer deployment strategy. SQLite is not a multi-instance shared database unless all instances use a correctly shared filesystem with SQLite locking guarantees.

Run `pytest backend/tests/test_content_graph.py backend/tests/test_draft_transitions_api.py` for pause/resume and approval integration coverage. Tests use a fake content agent and temporary SQLite files.

## Known gaps

* No draft management API yet (Day 8: save, edit, regenerate, version, compare, delete).
* The graph checks only exact forbidden-claim phrases and is not a comprehensive compliance checker.
* The vision route has no fallback provider (by design, see the contract).
* Image analysis has not been run against the live Gemini API in the test suite; do one manual
  check with a real key before the demo.
* Platform size guidance in `images/inspection.py` is a hint and should be re-checked against the
  platforms' current documentation.
