"""Analyse an uploaded image using mock or Gemini mode, with caching."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.config import settings
from app.images.inspection import InspectedImage, inspect_image
from app.services.image_analysis_cache import ImageAnalysisCache

logger = logging.getLogger(__name__)

PROMPT_VERSION = "v1"
Analyzer = Callable[[InspectedImage], Awaitable[Any]]


async def _default_analyzer(image: InspectedImage):
    """Select the configured image-analysis provider."""

    if settings.image_analysis_mode == "mock":
        from app.llm.agents.mock_image_analysis_agent import analyze_image

        return await analyze_image(image)

    if settings.image_analysis_mode == "gemini":
        if not settings.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is required when IMAGE_ANALYSIS_MODE=gemini")

        from app.llm.agents.image_analysis_agent import analyze_image

        return await analyze_image(image)

    raise ValueError("IMAGE_ANALYSIS_MODE must be 'mock' or 'gemini'")


async def analyze_uploaded_image(
    workspace_id: str,
    data: bytes,
    claimed_mime: str | None,
    *,
    cache: ImageAnalysisCache,
    analyzer: Analyzer | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Validate, cache, and analyse an uploaded image."""

    image = inspect_image(data, claimed_mime)

    # Keep mock and Gemini cache entries separate.
    mode = settings.image_analysis_mode if analyzer is None else "injected"
    cache_version = f"{PROMPT_VERSION}-{mode}"

    cached = None
    if not refresh:
        try:
            cached = await asyncio.to_thread(
                cache.get,
                workspace_id,
                image.sha256,
                cache_version,
            )
        except Exception:
            logger.warning("Image analysis cache read failed", exc_info=True)

    if cached is not None:
        return _response(
            image,
            cached["result"],
            cache_hit=True,
            provider=cached.get("provider"),
            model=cached.get("model"),
        )

    run = await (analyzer or _default_analyzer)(image)
    insights = run.insights.model_dump(mode="json")

    try:
        await asyncio.to_thread(
            lambda: cache.put(
                workspace_id,
                image.sha256,
                cache_version,
                provider=run.provider,
                model=run.model,
                mime_type=image.mime_type,
                width=image.width,
                height=image.height,
                size_bytes=image.size_bytes,
                result=insights,
            )
        )
    except Exception:
        logger.warning("Image analysis cache write failed", exc_info=True)

    return _response(
        image,
        insights,
        cache_hit=False,
        provider=run.provider,
        model=run.model,
    )


def _response(
    image: InspectedImage,
    insights: dict[str, Any],
    *,
    cache_hit: bool,
    provider: str | None,
    model: str | None,
) -> dict[str, Any]:
    return {
        "image": image.technical(),
        "platform_fit": image.platform_fit(),
        "insights": insights,
        "cache_hit": cache_hit,
        "provider": provider,
        "model": model,
        "prompt_version": PROMPT_VERSION,
    }
