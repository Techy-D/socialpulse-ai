import logging
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from app.core.config import settings
from app.llm.errors import (
    LLMTokenLimitError,
    OutputTruncatedError,
    TokenBudgetExceededError,
)
from app.llm.local import generate_local
from app.llm.router import PRIMARY_MODEL, build_router
from app.llm.tracing import end_observation, start_observation

logger = logging.getLogger(__name__)

_router = None

_USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def get_router():
    """Return the shared cloud Router instance, creating it when needed."""
    global _router

    if _router is None:
        _router = build_router()

    return _router


async def generate(
    messages: list[dict[str, Any]],
    *,
    task: str = "general",
    provider: str = "cloud",
    response_model: type[BaseModel] | None = None,
    fallback_to_local: bool = True,
    local_timeout_seconds: float = 600,
    model: str = PRIMARY_MODEL,
) -> dict[str, Any]:
    """
    Generate an AI response using cloud providers or local Ollama.

    Cloud is the default route. The model parameter selects the cloud
    router entry. If cloud generation fails, Ollama can be used as a
    local fallback when enabled.

    Every request is limited to ``settings.llm_max_completion_tokens``
    completion tokens, on cloud (``max_completion_tokens``) and on Ollama
    (``options.num_predict``). A cloud response that reports more tokens than
    the limit raises ``TokenBudgetExceededError``; one that stopped because it
    reached the limit raises ``OutputTruncatedError``. Neither is retried or
    sent to the local fallback.

    When ``settings.langfuse_enabled`` is true, the request and each provider
    attempt are traced with metadata only.
    """

    if provider not in ("cloud", "ollama"):
        raise ValueError("provider must be either 'cloud' or 'ollama'")

    trace = start_observation("llm.generate", metadata={"task": task})

    try:
        result = await _route(
            messages,
            task=task,
            provider=provider,
            response_model=response_model,
            fallback_to_local=fallback_to_local,
            local_timeout_seconds=local_timeout_seconds,
            model=model,
            trace=trace,
        )
    except BaseException as exc:
        end_observation(trace, metadata={"task": task}, error=exc)
        raise

    end_observation(
        trace,
        metadata={
            "task": task,
            "provider": result["provider"],
            "model": result["model"],
            "fallback_used": provider == "cloud" and result["provider"] == "ollama",
        },
    )

    return result


async def _route(
    messages: list[dict[str, Any]],
    *,
    task: str,
    provider: str,
    response_model: type[BaseModel] | None,
    fallback_to_local: bool,
    local_timeout_seconds: float,
    model: str,
    trace: Any,
) -> dict[str, Any]:
    """Run the cloud or local attempt, including the local fallback."""

    if provider == "ollama":
        return await _generate_local_traced(
            messages,
            task=task,
            response_model=response_model,
            timeout_seconds=local_timeout_seconds,
            trace=trace,
            is_fallback=False,
        )

    limit = settings.llm_max_completion_tokens

    # Filled in as the response arrives, so failures can still report them.
    usage = None
    provider_name = "unknown"
    actual_model = None

    attempt = start_observation(
        "llm.cloud",
        parent=trace,
        model=model,
        metadata={"task": task, "is_fallback": False},
    )

    def finish_attempt(error: BaseException | None = None) -> None:
        end_observation(
            attempt,
            metadata={
                "task": task,
                "provider": provider_name,
                "model": actual_model or model,
                "is_fallback": False,
            },
            error=error,
            model=actual_model,
            usage=_trace_usage(usage),
        )

    try:
        response = await get_router().acompletion(
            model=model,
            messages=messages,
            max_completion_tokens=limit,
        )

        choice = response.choices[0]
        content = choice.message.content

        usage = getattr(response, "usage", None)
        usage_data = {name: _token_count(usage, name) or 0 for name in _USAGE_FIELDS}

        provider_name = _provider_name(response)
        actual_model = response.model or "unknown"

        _enforce_token_limit(
            usage,
            finish_reason=getattr(choice, "finish_reason", None),
            limit=limit,
            task=task,
            provider_name=provider_name,
            model_name=actual_model,
        )

        if response_model is not None:
            response_model.model_validate_json(content)

        logger.info(
            "LLM request completed",
            extra={
                "task": task,
                "provider": provider_name,
                "model": actual_model,
                **usage_data,
            },
        )

        finish_attempt()

        return {
            "content": content,
            "provider": provider_name,
            "model": actual_model,
            "usage": usage_data,
        }

    except LLMTokenLimitError as exc:
        finish_attempt(exc)
        raise
    except Exception as exc:
        finish_attempt(exc)

        if not fallback_to_local or not settings.ollama_fallback_enabled:
            raise

        logger.warning(
            "Cloud LLM generation failed; trying local Ollama fallback",
            extra={"task": task, "error_type": type(exc).__name__},
        )

        return await _generate_local_traced(
            messages,
            task=task,
            response_model=response_model,
            timeout_seconds=local_timeout_seconds,
            trace=trace,
            is_fallback=True,
        )
    except BaseException as exc:
        # Cancellation: close the observation without changing what is raised.
        finish_attempt(exc)
        raise


async def _generate_local_traced(
    messages: list[dict[str, Any]],
    *,
    task: str,
    response_model: type[BaseModel] | None,
    timeout_seconds: float,
    trace: Any,
    is_fallback: bool,
) -> dict[str, Any]:
    """Call ``generate_local`` and trace the attempt."""
    metadata = {
        "task": task,
        "provider": "ollama",
        "model": settings.ollama_model,
        "is_fallback": is_fallback,
    }
    attempt = start_observation(
        "llm.ollama", parent=trace, model=settings.ollama_model, metadata=metadata
    )

    try:
        result = await generate_local(
            messages,
            task=task,
            response_model=response_model,
            timeout_seconds=timeout_seconds,
        )
    except BaseException as exc:
        # Token-limit errors carry a completion count; other errors have none.
        end_observation(
            attempt,
            metadata=metadata,
            error=exc,
            usage=_trace_usage({"completion_tokens": getattr(exc, "completion_tokens", None)}),
        )
        raise

    end_observation(attempt, metadata=metadata, usage=_trace_usage(result.get("usage")))

    return result


def _trace_usage(usage: Any) -> dict[str, int]:
    """Convert usage to Langfuse keys, omitting counts that are unknown."""
    keys = dict(zip(_USAGE_FIELDS, ("input", "output", "total")))
    counts = {key: _token_count(usage, name) for name, key in keys.items()}

    return {key: value for key, value in counts.items() if value is not None}


def _token_count(usage: Any, name: str) -> int | None:
    """Read a token count from object- or dict-shaped usage; None if unusable."""
    if usage is None:
        return None

    value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None

    return value


def _provider_name(response: Any) -> str:
    hidden_params = getattr(response, "_hidden_params", {}) or {}
    provider_name = hidden_params.get("custom_llm_provider")

    if provider_name:
        return provider_name

    routed_model = hidden_params.get("litellm_model_name")

    if isinstance(routed_model, str) and "/" in routed_model:
        return routed_model.split("/", 1)[0]

    return "unknown"


def _enforce_token_limit(
    usage: Any,
    *,
    finish_reason: Any,
    limit: int,
    task: str,
    provider_name: str,
    model_name: str,
) -> None:
    """Raise if the response overran or was cut off by the completion limit.

    Usage is checked first, then the finish reason. Missing usage is logged and
    allowed; the request-level cap was still sent to the provider.
    """
    completion_tokens = _token_count(usage, "completion_tokens")
    log_context = {
        "task": task,
        "provider": provider_name,
        "model": model_name,
        "completion_token_limit": limit,
    }

    if completion_tokens is None:
        logger.warning(
            "LLM response did not report completion usage; token budget not verified",
            extra=log_context,
        )
    elif completion_tokens > limit:
        logger.error(
            "LLM completion token budget exceeded",
            extra={**log_context, "completion_tokens": completion_tokens},
        )
        raise TokenBudgetExceededError(
            task=task,
            limit=limit,
            completion_tokens=completion_tokens,
            provider=provider_name,
            model=model_name,
        )

    if isinstance(finish_reason, str) and finish_reason.lower() == "length":
        logger.error(
            "LLM output truncated at the completion token limit",
            extra={**log_context, "completion_tokens": completion_tokens},
        )
        raise OutputTruncatedError(
            task=task,
            limit=limit,
            provider=provider_name,
            model=model_name,
            completion_tokens=completion_tokens,
        )
