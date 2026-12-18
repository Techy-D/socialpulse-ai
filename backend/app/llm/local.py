import logging
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.core.config import settings
from app.llm.errors import OutputTruncatedError, TokenBudgetExceededError

logger = logging.getLogger(__name__)


def _as_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None

    return value


async def generate_local(
    messages: list[dict[str, str]],
    *,
    task: str = "general",
    response_model: type[BaseModel] | None = None,
    timeout_seconds: float = 600,
) -> dict[str, Any]:
    """Generate and optionally validate a response using a local Ollama model.

    The request is limited to ``settings.llm_max_completion_tokens`` through
    ``options.num_predict``. Output reported as cut off by that limit raises
    ``OutputTruncatedError``; reported usage above it raises
    ``TokenBudgetExceededError``. Both checks run before structured-output
    validation.
    """

    limit = settings.llm_max_completion_tokens

    payload: dict[str, Any] = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
        "options": {"num_predict": limit},
    }

    if response_model is not None:
        payload["format"] = response_model.model_json_schema()

    url = f"{settings.ollama_base_url.rstrip('/')}/api/chat"

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()

    result = response.json()
    content = result["message"]["content"]

    prompt_tokens = _as_count(result.get("prompt_eval_count"))
    completion_tokens = _as_count(result.get("eval_count"))

    log_context = {
        "task": task,
        "provider": "ollama",
        "model": settings.ollama_model,
        "completion_token_limit": limit,
    }

    if completion_tokens is not None and completion_tokens > limit:
        logger.error(
            "LLM completion token budget exceeded",
            extra={**log_context, "completion_tokens": completion_tokens},
        )
        raise TokenBudgetExceededError(
            task=task,
            limit=limit,
            completion_tokens=completion_tokens,
            provider="ollama",
            model=settings.ollama_model,
        )

    if result.get("done_reason") == "length":
        logger.error(
            "LLM output truncated at the completion token limit",
            extra={**log_context, "completion_tokens": completion_tokens},
        )
        raise OutputTruncatedError(
            task=task,
            limit=limit,
            provider="ollama",
            model=settings.ollama_model,
            completion_tokens=completion_tokens,
        )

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
        "prompt_tokens": prompt_tokens or 0,
        "completion_tokens": completion_tokens or 0,
        "total_tokens": (prompt_tokens or 0) + (completion_tokens or 0),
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
