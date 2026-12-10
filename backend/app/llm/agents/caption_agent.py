
from typing import Any

from app.llm.gateway import generate
from app.llm.prompts.loader import build_prompt_messages
from app.llm.schemas.caption_generation import CaptionGeneration


async def generate_caption(
    topic: str,
    user_request: str,
    *,
    provider: str = "cloud",
) -> dict[str, Any]:
    """Generate a caption using the shared versioned prompt."""

    messages = build_prompt_messages(
        "caption_generation",
        user_request,
        topic=topic,
    )

    return await generate(
        messages,
        task="caption_generation",
        provider=provider,
        response_model=CaptionGeneration,
    )
