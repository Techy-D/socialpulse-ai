import logging
from typing import Any

from app.llm.router import PRIMARY_MODEL, build_router

logger = logging.getLogger(__name__)

_router = None


def get_router():
    """Return the shared Router instance, creating it when needed."""
    global _router

    if _router is None:
        _router = build_router()

    return _router


async def generate(
    messages: list[dict[str, str]],
    *,
    task: str = "general",
) -> dict[str, Any]:
    """
    Generate an AI response through the SocialPulse LLM gateway.

    Provider failures are handled by LiteLLM's configured retry
    and fallback policies.
    """
    response = await get_router().acompletion(
        model=PRIMARY_MODEL,
        messages=messages,
    )

    message = response.choices[0].message
    usage = response.usage

    usage_data = {
        "prompt_tokens": usage.prompt_tokens if usage else 0,
        "completion_tokens": usage.completion_tokens if usage else 0,
        "total_tokens": usage.total_tokens if usage else 0,
    }

    hidden_params = getattr(response, "_hidden_params", {}) or {}

    provider = hidden_params.get("custom_llm_provider")

    if not provider:
        routed_model = hidden_params.get("litellm_model_name")

        if isinstance(routed_model, str) and "/" in routed_model:
            provider = routed_model.split("/", 1)[0]
        else:
            provider = "unknown"

    model_id = hidden_params.get("model_id")
    model = response.model or "unknown"

    # Log usage metadata only. Never log API keys or prompt contents.
    logger.info(
        "LLM request completed",
        extra={
            "task": task,
            "provider": provider,
            "model": model,
            "model_id": model_id,
            **usage_data,
        },
    )

    return {
        "content": message.content,
        "provider": provider,
        "model": model,
        "usage": usage_data,
    }
