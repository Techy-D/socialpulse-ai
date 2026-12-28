import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID

from app.analytics.strategy_analysis import StrategyAnalysis
from app.core.config import settings
from app.db.supabase_client import get_supabase_client
from app.llm.gateway import generate
from app.llm.prompts.loader import build_prompt_messages
from app.llm.router import PRIMARY_MODEL
from app.llm.schemas.strategy_explanation import StrategyExplanation
from app.services.llm_response_cache import (
    CachedLLMResponse,
    LLMResponseCache,
    SupabaseLLMResponseCache,
    build_cache_key,
)

logger = logging.getLogger(__name__)

TASK = "strategy_explanation"
# Matches the template in prompts/v1. Change it together with the template.
PROMPT_VERSION = "v1"


async def generate_strategy_explanation(
    analysis: StrategyAnalysis,
    *,
    provider: str = "cloud",
    workspace_id: UUID | str | None = None,
    cache: LLMResponseCache | None = None,
) -> StrategyExplanation:
    """Explain a computed strategy analysis using the shared versioned prompt.

    Cloud requests with a valid ``workspace_id`` are cached for that workspace.
    Cache failures never stop generation.

    Raises if generation fails, the response does not match the schema, or
    its IDs do not match the analysis.
    """

    analysis_data = analysis.to_dict()

    # The cloud route does not send response_model to the provider, so the
    # expected structure has to be part of the messages.
    user_request = (
        "Explain the strategy analysis. Return only a JSON object, without "
        "Markdown fences, matching this JSON schema. List findings as all "
        "strengths, then all weaknesses, each in the supplied order.\n"
        f"{json.dumps(StrategyExplanation.model_json_schema())}"
    )

    messages = build_prompt_messages(
        "strategy_explanation",
        user_request,
        version=PROMPT_VERSION,
        analysis_json=json.dumps(analysis_data),
    )

    cache_key = None

    if provider == "cloud" and _is_uuid(workspace_id):
        if cache is None:
            cache = await _best_effort(_default_cache)

        if cache is not None:
            cache_key = build_cache_key(
                messages=messages,
                task=TASK,
                provider=provider,
                model=PRIMARY_MODEL,
                prompt_version=PROMPT_VERSION,
                max_completion_tokens=settings.llm_max_completion_tokens,
                response_model=StrategyExplanation,
            )

    if cache_key is not None:
        cached = await _best_effort(cache.get, workspace_id, cache_key)

        if cached is not None:
            try:
                return _parse_explanation(cached.content, analysis_data)
            except Exception as exc:  # noqa: BLE001 - a bad entry is a miss
                _log_cache_failure(exc)
                await _best_effort(cache.delete, workspace_id, cache_key)

    result = await generate(
        messages,
        task=TASK,
        provider=provider,
        response_model=StrategyExplanation,
        model=PRIMARY_MODEL,
    )

    explanation = _parse_explanation(result["content"], analysis_data)

    # A local fallback answer must not be served later as a cloud answer.
    if cache_key is not None and result.get("provider") != "ollama":
        await _best_effort(_store, cache, workspace_id, cache_key, result)

    return explanation


def _parse_explanation(content: str, analysis_data: Mapping[str, Any]) -> StrategyExplanation:
    explanation = StrategyExplanation.model_validate_json(content)
    return explanation.check_against(analysis_data)


def _is_uuid(value: Any) -> bool:
    try:
        UUID(str(value))
    except ValueError:
        return False

    return True


def _default_cache() -> LLMResponseCache:
    # Created on first use, so importing this module needs no database.
    return SupabaseLLMResponseCache(get_supabase_client())


def _store(
    cache: LLMResponseCache,
    workspace_id: UUID | str,
    cache_key: str,
    result: Mapping[str, Any],
) -> None:
    usage = result.get("usage") or {}

    cache.set(
        workspace_id,
        cache_key,
        CachedLLMResponse(
            content=result["content"],
            provider=result["provider"],
            model=result["model"],
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
        ),
        task=TASK,
        prompt_version=PROMPT_VERSION,
    )


async def _best_effort(operation: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking cache operation in a thread, returning None on failure."""
    try:
        return await asyncio.to_thread(operation, *args)
    except Exception as exc:  # noqa: BLE001 - caching is optional
        _log_cache_failure(exc)
        return None


def _log_cache_failure(exc: Exception) -> None:
    # Only the type: messages can carry model output or identifiers.
    logger.warning(
        "Strategy explanation cache unavailable",
        extra={"error_type": type(exc).__name__},
    )
