import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.llm.gateway import generate
from app.llm.prompts.loader import build_prompt_messages
from app.llm.router import PRIMARY_MODEL
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
)
from app.services.llm_response_cache import (
    CachedLLMResponse,
    LLMResponseCache,
    build_cache_key,
)

logger = logging.getLogger(__name__)

TASK = "multi_platform_content_generation"
# Matches the template in prompts/v1. Change it together with the template.
PROMPT_VERSION = "v1"
_USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


async def generate_content_drafts(
    request: ContentGenerationRequest,
    *,
    provider: str = "cloud",
    workspace_id: str | UUID | None = None,
    cache: LLMResponseCache | None = None,
) -> dict[str, Any]:
    """Generate Instagram, YouTube and LinkedIn drafts in one request.

    Returns the gateway response envelope. Responses are cached only for cloud
    calls that have both ``cache`` and a valid ``workspace_id``. A cache hit
    reports the token usage of the original call. Cache failures never fail
    the call.
    """

    messages = build_prompt_messages(
        "multi_platform_content_generation",
        request.user_request or f"Create content about {request.topic}.",
        topic=request.topic,
        brand_profile=request.brand_profile.model_dump_json(indent=2),
        trend_insights=json.dumps(
            [item.model_dump() for item in request.trend_insights],
            indent=2,
        ),
        performance_insights=json.dumps(
            [item.model_dump() for item in request.performance_insights],
            indent=2,
        ),
        version=PROMPT_VERSION,
    )
    cache_key = None
    if cache is not None and provider == "cloud" and _is_workspace_id(workspace_id):
        cache_key = build_cache_key(
            messages=messages,
            task=TASK,
            provider=provider,
            model=PRIMARY_MODEL,
            prompt_version=PROMPT_VERSION,
            max_completion_tokens=settings.llm_max_completion_tokens,
            response_model=ContentDrafts,
        )

    if cache_key is not None:
        cached = await _read_cache(cache, workspace_id, cache_key)
        if cached is not None:
            return cached

    # PRIMARY_MODEL is a cloud model, so local providers keep their own default.
    route = {"model": PRIMARY_MODEL} if provider == "cloud" else {}

    response = await generate(
        messages,
        task=TASK,
        provider=provider,
        response_model=ContentDrafts,
        **route,
    )

    # A fallback answer must not be stored under the cloud cache key.
    if cache_key is not None and response.get("provider") != "ollama":
        # Invalid drafts are returned unchanged, as before, but never stored.
        try:
            ContentDrafts.model_validate_json(response["content"])
        except (KeyError, TypeError, ValueError):
            return response
        await _write_cache(cache, workspace_id, cache_key, response, provider)

    return response


def _log_cache_failure(operation: str, exc: Exception) -> None:
    # Only the type: messages can carry model output or identifiers.
    logger.warning(
        "%s cache %s failed: %s",
        TASK,
        operation,
        type(exc).__name__,
    )


def _is_workspace_id(workspace_id: str | UUID | None) -> bool:
    try:
        UUID(str(workspace_id))
    except (ValueError, TypeError, AttributeError):
        return False
    return True


async def _read_cache(
    cache: LLMResponseCache,
    workspace_id: str | UUID,
    cache_key: str,
) -> dict[str, Any] | None:
    """Return a validated hit, or None so that the gateway is called."""
    try:
        entry = await asyncio.to_thread(cache.get, workspace_id, cache_key)
    except Exception:  # noqa: BLE001 - any backend failure is a miss
        return None
    if entry is None:
        return None

    try:
        ContentDrafts.model_validate_json(entry.content)
        return {
            "content": entry.content,
            "provider": entry.provider,
            "model": entry.model,
            "usage": {name: getattr(entry, name) for name in _USAGE_FIELDS},
        }
    except Exception:  # noqa: BLE001 - any bad entry is regenerated
        # A bad entry would otherwise be served again until it expires.
        try:
            await asyncio.to_thread(cache.delete, workspace_id, cache_key)
        except Exception as exc:  # noqa: BLE001 - deletion is best-effort
            _log_cache_failure("delete", exc)
        return None


async def _write_cache(
    cache: LLMResponseCache,
    workspace_id: str | UUID,
    cache_key: str,
    response: Mapping[str, Any],
    provider: str,
) -> None:
    """Store a response that has already passed validation, if possible."""
    try:
        usage = response.get("usage") or {}
        tokens = {name: usage.get(name) or 0 for name in _USAGE_FIELDS}
        entry = CachedLLMResponse(
            content=response["content"],
            provider=response.get("provider") or provider,
            model=response.get("model") or PRIMARY_MODEL,
            **tokens,
        )
        await asyncio.to_thread(
            cache.set,
            workspace_id,
            cache_key,
            entry,
            task=TASK,
            prompt_version=PROMPT_VERSION,
        )
    except Exception as exc:  # noqa: BLE001 - a failed write must not fail generation
        _log_cache_failure("write", exc)
