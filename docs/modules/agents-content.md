# Agents & Content module

Steward: SSB. Day 9 block (vision analysis) taken over by MAV.
This note describes what the repository contains; update it at the end of each block.

## Purpose

Shared LLM access (cloud with fallbacks, local fallback), versioned prompts, schema-checked outputs, and the agents built on them: captions, multi-platform drafts, strategy explanations, image analysis, image generation, and image processing.

## Data flow

1. An agent builds messages from a versioned prompt (`backend/app/llm/prompts/v1/*.txt`).
2. `generate()` (`backend/app/llm/gateway.py`) sends them through the LiteLLM router (`router.py`): Gemini first, then Groq, then OpenRouter. Optional local fallback to Ollama (`local.py`).
3. The answer is validated against a Pydantic schema (`backend/app/llm/schemas/*.py`).
4. Usage (provider, model, token counts) is logged. Prompts and keys are never logged.

Image analysis (Day 9): upload -> `app/images/inspection.py` (validate image and extract facts) -> `app/services/image_analysis.py` (cache lookup) -> `image_analysis_agent.analyze_image()` on the `VISION_MODEL` route -> schema check -> cache -> response.

Image generation (Day 10): draft -> `images/prompting.py` (clean and build prompt) -> `images/generation.py` (configured providers, retries and fallbacks) -> image validation -> `GeneratedImageResult`.

Image processing and storage (Day 11): generated image -> `images/processing.py` (decode, crop, resize and convert to the platform output format) -> `services/image_storage.py` (store processed image) -> `services/image_pipeline.py` (coordinate generation, processing and storage) -> API response.

## Files

| Area | Files |
|---|---|
| Gateway | `llm/gateway.py`, `llm/router.py`, `llm/local.py` |
| Prompts | `llm/prompts/loader.py`, `llm/prompts/v1/{caption_generation, multi_platform_content_generation, strategy_explanation, image_analysis}.txt` |
| Schemas | `llm/schemas/{caption_generation, content_generation, strategy_explanation, image_analysis}.py` |
| Agents | `llm/agents/{caption_agent, content_generation_agent, strategy_agent, image_analysis_agent}.py` |
| Image inspection | `images/inspection.py` |
| Image generation | `images/prompting.py`, `images/generation.py`, `images/errors.py` |
| Image processing | `images/processing.py` |
| Image services | `services/image_analysis.py`, `services/image_analysis_cache.py`, `services/image_generation.py`, `services/image_storage.py`, `services/image_pipeline.py` |
| Endpoints | `api/v1/image_analysis.py`, `api/v1/image_generation.py` |
| Live check | `scripts/try_image_generation.py` |

## Tables and storage

`image_analysis_cache` stores image-analysis results and metadata; image bytes are not stored in this table.

Generated and processed images are stored through the image storage service. Storage paths should be workspace-scoped, and access should follow the application's workspace authorization rules.

Drafts, trends and the other tables are documented in `docs/database-mapping.md`.

## Image generation (Day 10)

Draft in, generated image out, through `generate_image_for_draft()`.

The prompt builder cleans and length-caps the prompt and selects the requested platform dimensions and style. The generation module tries the configured providers in order, retries temporary errors with backoff, and moves to another provider for eligible credential or quota errors. A content-policy refusal stops the provider chain.

| Area | Files |
|---|---|
| Prompt construction | `images/prompting.py` |
| Providers, retries and fallbacks | `images/generation.py`, `images/errors.py` |
| Draft integration | `services/image_generation.py` |
| Live check | `scripts/try_image_generation.py` |

Day 10 dimensions are provider-request dimensions. The Day 11 processing pipeline is responsible for producing the final platform dimensions.

Tests: `tests/test_image_prompting.py`, `tests/test_image_generation_providers.py`, `tests/test_image_generation.py`, `tests/test_image_generation_fixture.py`.

## Image processing and storage (Day 11)

The Day 11 pipeline takes a generated image, processes it for the selected platform, and stores the processed result.

Processing responsibilities:
- Decode and validate the generated image.
- Apply image orientation correction where supported.
- Crop and resize to the configured platform output dimensions.
- Convert the output to the selected image format.
- Validate the processed output and calculate its metadata and hash.

Storage responsibilities:
- Store processed image bytes through the image storage service.
- Use workspace-scoped storage paths.
- Return storage metadata rather than exposing storage credentials.
- Keep storage access behind the backend service and workspace authorization.

The pipeline coordinates the generation, processing and storage steps. The API endpoint provides the workspace-authorized entry point for image generation.

| Area | Files |
|---|---|
| Processing | `images/processing.py` |
| Storage | `services/image_storage.py` |
| Pipeline | `services/image_pipeline.py` |
| API | `api/v1/image_generation.py` |
| Tests | `tests/test_image_processing.py`, `tests/test_image_storage.py`, `tests/test_image_pipeline.py`, `tests/test_image_generation_api.py` |

## How to test

Run the existing LLM and image-analysis tests:

```bash
cd backend

pytest tests/test_llm_gateway.py tests/test_prompt_loader.py tests/test_caption_agent.py ^
       tests/test_content_generation_agent.py tests/test_content_generation_fixture.py ^
       tests/test_llm_structured_output.py tests/test_llm_local_fallback.py

pytest tests/test_image_inspection.py tests/test_image_analysis_service.py ^
       tests/test_image_analysis_schema.py tests/test_image_analysis_agent.py ^
       tests/test_image_analysis_api.py
```

Run the Day 10 and Day 11 tests:

```bash
pytest tests/test_image_prompting.py tests/test_image_generation_providers.py ^
       tests/test_image_generation.py tests/test_image_generation_fixture.py ^
       tests/test_image_processing.py tests/test_image_storage.py ^
       tests/test_image_pipeline.py tests/test_image_generation_api.py
```

No automated test should require a live image-generation provider or real storage credentials. Provider and storage calls should be mocked in tests.

## Day 6 — Checkpointed content review graph

The existing opportunity `generate-drafts` API calls the existing content-generation agent once and persists its three platform-specific rows through `persist_opportunity_drafts`. It then calls `app.agents.content_graph.start_content_graph()` once per persisted row, using the returned draft UUID as the checkpoint identity and seeding the graph with that row's platform and stored content. The graph validates/normalizes the platform-specific schema, checks brand forbidden-claim phrases, and interrupts at human review. This avoids additional LLM calls and keeps one-to-one draft/checkpoint mapping. `resume_content_graph()` resumes only after the existing draft-transition RPC confirms the requested terminal status.

Checkpoints use `AsyncSqliteSaver` at `LANGGRAPH_CHECKPOINT_PATH` (default `./data/langgraph-checkpoints/checkpoints.sqlite`). The stable thread ID is `content-draft:<persisted draft UUID>`. The transition API verifies the RPC result's workspace, draft, and status before resuming. Rejection terminates the graph. The graph does not publish or persist draft records.

The transition response includes `graph_resume_status`. If approval/rejection committed but graph resume failed, it returns `pending` without implying rollback. The same actor can retry the same transition request; after a duplicate-transition conflict, the handler verifies the current draft row and latest matching audit entry, then resumes the graph. Completed checkpoints are idempotent. If checkpoint creation fails after draft persistence, retry the existing generate-drafts request; existing rows are reused and are not regenerated.

The SQLite file must live on a durable persistent volume. The default `data/langgraph-checkpoints/` directory is Git-ignored; if `LANGGRAPH_CHECKPOINT_PATH` points inside the repository, keep it under that directory. Ephemeral disks lose checkpoints on restart. Same-thread graph calls are serialized within one runtime; multiple processes still require external coordination or a single-writer deployment strategy. SQLite is not a multi-instance shared database unless all instances use a correctly shared filesystem with SQLite locking guarantees.

Run `pytest backend/tests/test_content_graph.py backend/tests/test_draft_transitions_api.py` for pause/resume and approval integration coverage. Tests use a fake content agent and temporary SQLite files.

## Known gaps

Day 7 compliance checks run in the content graph before review. Duplicate references are loaded from `drafts` using explicit workspace and platform filters, excluding draft IDs in the current generation batch. Claim detection is conservative: listed factual markers require evidence, but no product evidence source exists in the current brand-profile contract, so those findings ask for human substantiation rather than declaring claims false. YouTube title (100 characters) and description (5,000 characters) limits are configurable and sourced in `docs/contracts/agents.md`; Instagram, LinkedIn and hashtag limits are deliberately unconfigured. Embedding-provider unavailability leaves duplicate review unresolved for the human.

Draft comparison uses an ordered UUID keyset with an upper UUID bound. This avoids offset shifts and progresses correctly through short server-capped pages, but UUIDs are not chronological: a concurrent insert with an ID below the captured upper bound can be observed during the run. This is not a transaction snapshot.

- Draft version history is stored in `draft_versions`; migration 0025 must be applied before Day 8 endpoints are deployed.
- The LangGraph content graph checks only exact configured forbidden-claim phrases and is not a comprehensive compliance checker.
- The vision route has no fallback provider (by design, see the contract).
- Image analysis has not been run against the live Gemini API in the test suite; do one manual check with a real key before the demo.
- Image-generation provider request formats need a live check with valid credentials.
- Provider usage and image-generation cost controls are still a follow-up task (Day 12).
- Platform image dimensions and format requirements should be re-checked against current platform documentation.

## Day 8 — Draft management

`app.api.v1.draft_management` provides workspace-scoped save, edit, regenerate, version history, comparison, review recovery, and discard operations. The service calls `create_draft_with_version` and `update_draft_content_version`; these transaction boundaries preserve full immutable snapshots, increment `content_revision`, and maintain audit records. A draft insert trigger also records version 1 for drafts created by the existing opportunity-generation RPC. Regeneration reuses the existing content-generation agent and linked opportunity context where available. Review policies come from stored workspace brand-safety settings and linked product data, not caller-supplied forbidden claims. All content revisions are checked with the Day 7 compliance checker before review. Revision-scoped LangGraph threads and approval-time persisted-content comparison prevent a prior revision's checks from authorizing changed content. Editing/regeneration is limited to `draft` and `rejected`; discard uses the established approval state machine.

Version history is newest-first and bounded to 100 records per request. It uses a `before_version` cursor derived from the last (oldest) version in each page, so inserting a newer version between page requests does not shift or repeat older results. Continue with `next_before_version` until an empty page is returned. SQLite graph checkpoints still require durable storage, and multi-process resume needs the deployment's shared-volume and coordination guarantees. See `docs/contracts/agents.md` for endpoint JSON contracts.
