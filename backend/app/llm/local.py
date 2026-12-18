import logging
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.core.config import settings

logger = logging.getLogger(__name__)


async def generate_local(
    messages: list[dict[str, str]],
    *,
    task: str = "general",
    response_model: type[BaseModel] | None = None,
    timeout_seconds: float = 600,
) -> dict[str, Any]:
    """Generate and optionally validate a response using a local Ollama model."""

    payload: dict[str, Any] = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
    }

    if response_model is not None:
        payload["format"] = response_model.model_json_schema()

    url = f"{settings.ollama_base_url.rstrip('/')}/api/chat"

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()

    result = response.json()
    content = result["message"]["content"]

    if response_model is not None:
        try:
            response_model.model_validate_json(content)
        except ValidationError:
            logger.warning(
                "Local model returned invalid structured output",
                extra={"task": task},
            )
            raise

    usage = {
        "prompt_tokens": result.get("prompt_eval_count", 0) or 0,
        "completion_tokens": result.get("eval_count", 0) or 0,
        "total_tokens": (
            (result.get("prompt_eval_count", 0) or 0) + (result.get("eval_count", 0) or 0)
        ),
    }

    logger.info(
        "Local LLM request completed",
        extra={
            "task": task,
            "provider": "ollama",
            "model": settings.ollama_model,
            **usage,
        },
    )

    return {
        "content": content,
        "provider": "ollama",
        "model": settings.ollama_model,
        "usage": usage,
    }
