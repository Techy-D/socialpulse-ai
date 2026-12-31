"""Optional, metadata-only Langfuse tracing for the LLM gateway.

Callers pass identifiers, counts and flags only, never prompts or generated
content. Nothing in this module raises: a tracing failure is logged by
exception type and otherwise ignored.
"""

import logging
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)

_client: Any = None
_initialised = False


def _get_client() -> Any:
    """Return the shared Langfuse client, or None when tracing is unavailable."""
    global _client, _initialised

    if not settings.langfuse_enabled:
        return None

    if _initialised:
        return _client

    # Set first, so a failed setup is not retried on every request.
    _initialised = True

    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        logger.warning("Langfuse tracing is enabled but credentials are missing")
        return None

    try:
        from langfuse import Langfuse
        from langfuse.span_filter import is_langfuse_span
        from opentelemetry.sdk.trace import TracerProvider

        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            base_url=settings.langfuse_base_url or None,
            # A private provider and a strict filter keep out spans from other
            # instrumentation (such as LiteLLM), which may contain prompts.
            tracer_provider=TracerProvider(),
            should_export_span=is_langfuse_span,
        )
    except Exception as exc:  # noqa: BLE001 - tracing setup must never break requests
        logger.warning(
            "Langfuse tracing could not be initialised",
            extra={"error_type": type(exc).__name__},
        )

    return _client


def start_observation(
    name: str,
    *,
    metadata: dict[str, Any],
    parent: Any = None,
    model: str | None = None,
) -> Any:
    """Start a span, or a generation when ``model`` is given.

    Returns None if tracing is off or fails. The observation is not made
    "current", so the SDK never records exception messages or stack traces.
    """
    try:
        owner = parent if parent is not None else _get_client()

        if owner is None:
            return None

        if model is None:
            return owner.start_observation(name=name, metadata=metadata)

        return owner.start_observation(
            name=name, as_type="generation", model=model, metadata=metadata
        )
    except Exception as exc:  # noqa: BLE001 - tracing must never break requests
        _log_failure(exc)
        return None


def end_observation(
    observation: Any,
    *,
    metadata: dict[str, Any],
    error: BaseException | None = None,
    model: str | None = None,
    usage: dict[str, int] | None = None,
) -> None:
    """Record the outcome and end an observation. Only the error type is kept."""
    if observation is None:
        return

    try:
        details: dict[str, Any] = {
            "metadata": {**metadata, "success": error is None},
        }

        if error is not None:
            details["metadata"]["error_type"] = type(error).__name__
            details["level"] = "ERROR"
            details["status_message"] = type(error).__name__

        if model is not None:
            details["model"] = model

        if usage:
            details["usage_details"] = usage

        observation.update(**details)
    except Exception as exc:  # noqa: BLE001 - tracing must never break requests
        _log_failure(exc)

    try:
        observation.end()
    except Exception as exc:  # noqa: BLE001 - tracing must never break requests
        _log_failure(exc)


def _log_failure(exc: Exception) -> None:
    logger.warning("Langfuse tracing failed", extra={"error_type": type(exc).__name__})
