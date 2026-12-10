import json
from typing import Any

from app.llm.gateway import generate
from app.llm.prompts.loader import build_prompt_messages
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
)


async def generate_content_drafts(
    request: ContentGenerationRequest,
    *,
    provider: str = "cloud",
) -> dict[str, Any]:
    """Generate Instagram, YouTube and LinkedIn drafts in one request."""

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
    )

    return await generate(
        messages,
        task="multi_platform_content_generation",
        provider=provider,
        response_model=ContentDrafts,
    )
