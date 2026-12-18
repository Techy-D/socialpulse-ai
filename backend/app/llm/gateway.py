import logging
from typing import Any

from pydantic import BaseModel

from app.core.config import settings
from app.llm.local import generate_local
from app.llm.router import PRIMARY_MODEL, build_router

logger = logging.getLogger(__name__)

_router = None


def get_router():
    """Return the shared cloud Router instance, creating it when needed."""
    global _router

    if _router is None:
        _router = build_router()

    return _router


async def generate(
    messages: list[dict[str, str]],
    *,
    task: str = "general",
    provider: str = "cloud",
    response_model: type[BaseModel] | None = None,
    fallback_to_local: bool = True,
    local_timeout_seconds: float = 600,
) -> dict[str, Any]:
    """
    Generate an AI response using cloud providers or local Ollama.

    Cloud is the default route. If cloud generation fails,
    Ollama can be used as a local fallback.
    """

    if provider == "ollama":
        return await generate_local(
            messages,
            task=task,
            response_model=response_model,
            timeout_seconds=local_timeout_seconds,
        )

    if provider != "cloud":
        raise ValueError("provider must be either 'cloud' or 'ollama'")

    try:
        response = await get_router().acompletion(
            model=PRIMARY_MODEL,
            messages=messages,
        )

        message = response.choices[0].message
        content = message.content

        if response_model is not None:
            response_model.model_validate_json(content)

        usage = response.usage

        usage_data = {
            "prompt_tokens": usage.prompt_tokens if usage else 0,
            "completion_tokens": usage.completion_tokens if usage else 0,
            "total_tokens": usage.total_tokens if usage else 0,
        }

        hidden_params = getattr(response, "_hidden_params", {}) or {}
        provider_name = hidden_params.get("custom_llm_provider")

        if not provider_name:
            routed_model = hidden_params.get("litellm_model_name")

            if isinstance(routed_model, str) and "/" in routed_model:
                provider_name = routed_model.split("/", 1)[0]
            else:
                provider_name = "unknown"

        model = response.model or "unknown"

        logger.info(
            "LLM request completed",
            extra={
                "task": task,
                "provider": provider_name,
                "model": model,
                **usage_data,
            },
        )

        return {
            "content": content,
            "provider": provider_name,
            "model": model,
            "usage": usage_data,
        }

    except Exception as exc:
        if not fallback_to_local or not settings.ollama_fallback_enabled:
            raise

        logger.warning(
            "Cloud LLM generation failed; trying local Ollama fallback",
            extra={"task": task, "error_type": type(exc).__name__},
        )

        return await generate_local(
            messages,
            task=task,
            response_model=response_model,
            timeout_seconds=local_timeout_seconds,
        )
