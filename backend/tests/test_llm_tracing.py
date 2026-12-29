import asyncio
import inspect
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import langfuse
import pytest
from langfuse.span_filter import is_langfuse_span
from opentelemetry.sdk.trace import TracerProvider

from app.core.config import Settings, settings
from app.llm import gateway, tracing

SECRET_PROMPT = "SECRET-PROMPT"
SECRET_OUTPUT = "SECRET-OUTPUT"
SECRET_ERROR = "SECRET-ERROR-MESSAGE"


@pytest.fixture(autouse=True)
def isolated_tracing(monkeypatch):
    monkeypatch.setattr(tracing, "_client", None)
    monkeypatch.setattr(tracing, "_initialised", False)

    # Explicit values, so a local .env cannot affect the tests.
    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "test-public-key")
    monkeypatch.setattr(settings, "langfuse_secret_key", "test-secret-key")
    monkeypatch.setattr(settings, "langfuse_base_url", "https://langfuse.invalid")


@pytest.fixture(autouse=True)
def constructor(monkeypatch):
    # Autouse, so no test can build a real client. tracing.py imports
    # Langfuse inside the function, so patching the package is enough.
    mock = MagicMock()
    monkeypatch.setattr(langfuse, "Langfuse", mock)
    return mock


def warnings_from_tracing(caplog):
    return [r for r in caplog.records if r.name == tracing.__name__]


# Disabled and unconfigured


def test_tracing_is_disabled_by_default():
    assert Settings.model_fields["langfuse_enabled"].default is False


def test_disabled_tracing_creates_no_client(monkeypatch, constructor, caplog):
    monkeypatch.setattr(settings, "langfuse_enabled", False)

    observation = tracing.start_observation("llm.generate", metadata={"task": "t"})

    assert observation is None
    assert tracing._initialised is False
    constructor.assert_not_called()
    assert warnings_from_tracing(caplog) == []


@pytest.mark.parametrize(
    "missing",
    [
        ("langfuse_public_key",),
        ("langfuse_secret_key",),
        ("langfuse_public_key", "langfuse_secret_key"),
    ],
)
def test_missing_credentials_create_no_client(monkeypatch, constructor, caplog, missing):
    for name in missing:
        monkeypatch.setattr(settings, name, "")

    for _ in range(2):
        assert tracing.start_observation("llm.generate", metadata={}) is None

    constructor.assert_not_called()
    # Warned once, not on every request.
    assert len(warnings_from_tracing(caplog)) == 1


# Initialization


def test_initializes_client_once(constructor):
    tracing.start_observation("first", metadata={})
    tracing.start_observation("second", metadata={})

    constructor.assert_called_once()
    options = constructor.call_args.kwargs
    assert options["public_key"] == "test-public-key"
    assert options["secret_key"] == "test-secret-key"
    assert options["base_url"] == "https://langfuse.invalid"
    assert isinstance(options["tracer_provider"], TracerProvider)
    assert options["should_export_span"] is is_langfuse_span
    assert constructor.return_value.start_observation.call_count == 2


def test_empty_base_url_uses_sdk_default(monkeypatch, constructor):
    monkeypatch.setattr(settings, "langfuse_base_url", "")

    tracing.start_observation("llm.generate", metadata={})

    assert constructor.call_args.kwargs["base_url"] is None


@pytest.mark.parametrize("failure", ["constructor", "missing_package"])
def test_initialization_failure_is_swallowed_and_not_retried(
    monkeypatch, constructor, caplog, failure
):
    if failure == "constructor":
        constructor.side_effect = RuntimeError(SECRET_ERROR)
    else:
        monkeypatch.setitem(sys.modules, "langfuse", None)

    for _ in range(2):
        assert tracing.start_observation("llm.generate", metadata={}) is None

    assert constructor.call_count == (1 if failure == "constructor" else 0)
    assert len(warnings_from_tracing(caplog)) == 1
    assert SECRET_ERROR not in caplog.text


# Starting observations


def test_starts_span_with_metadata(constructor):
    client = constructor.return_value

    observation = tracing.start_observation("llm.generate", metadata={"task": "t"})

    assert observation is client.start_observation.return_value
    client.start_observation.assert_called_once_with(name="llm.generate", metadata={"task": "t"})


def test_starts_generation_with_model(constructor):
    client = constructor.return_value

    tracing.start_observation("llm.cloud", metadata={"task": "t"}, model="m")

    client.start_observation.assert_called_once_with(
        name="llm.cloud", as_type="generation", model="m", metadata={"task": "t"}
    )


def test_child_is_started_on_its_parent(constructor):
    parent = MagicMock()

    observation = tracing.start_observation("llm.cloud", metadata={}, parent=parent, model="m")

    assert observation is parent.start_observation.return_value
    parent.start_observation.assert_called_once_with(
        name="llm.cloud", as_type="generation", model="m", metadata={}
    )
    constructor.assert_not_called()


@pytest.mark.parametrize("use_parent", [False, True])
def test_start_failure_is_swallowed(constructor, caplog, use_parent):
    owner = MagicMock() if use_parent else constructor.return_value
    owner.start_observation.side_effect = RuntimeError(SECRET_ERROR)

    observation = tracing.start_observation(
        "llm.generate", metadata={}, parent=owner if use_parent else None
    )

    assert observation is None
    assert warnings_from_tracing(caplog)[-1].error_type == "RuntimeError"
    assert SECRET_ERROR not in caplog.text


# Ending observations


def test_successful_observation_is_updated_then_ended():
    observation = MagicMock()
    metadata = {"task": "t"}

    tracing.end_observation(observation, metadata=metadata)

    assert [c[0] for c in observation.method_calls] == ["update", "end"]
    observation.update.assert_called_once_with(metadata={"task": "t", "success": True})
    assert metadata == {"task": "t"}


def test_model_and_usage_are_forwarded():
    observation = MagicMock()
    usage = {"input": 1, "output": 2, "total": 3}

    tracing.end_observation(observation, metadata={}, model="m", usage=usage)

    observation.update.assert_called_once_with(
        metadata={"success": True}, model="m", usage_details=usage
    )


def test_empty_usage_is_omitted():
    observation = MagicMock()

    tracing.end_observation(observation, metadata={}, usage={})

    assert "usage_details" not in observation.update.call_args.kwargs


@pytest.mark.parametrize(
    "error",
    [RuntimeError(SECRET_ERROR), ValueError(SECRET_PROMPT), asyncio.CancelledError()],
)
def test_error_records_only_the_exception_type(error):
    observation = MagicMock()
    name = type(error).__name__

    tracing.end_observation(observation, metadata={"task": "t"}, error=error)

    observation.update.assert_called_once_with(
        metadata={"task": "t", "success": False, "error_type": name},
        level="ERROR",
        status_message=name,
    )
    observation.end.assert_called_once_with()
    recorded = repr(observation.mock_calls)
    assert SECRET_ERROR not in recorded
    assert SECRET_PROMPT not in recorded


@pytest.mark.parametrize("failing", [("update",), ("end",), ("update", "end")])
def test_update_and_end_failures_are_swallowed(caplog, failing):
    observation = MagicMock()
    for method in failing:
        getattr(observation, method).side_effect = RuntimeError(SECRET_ERROR)

    tracing.end_observation(observation, metadata={})

    # end() is attempted even when update() fails.
    observation.end.assert_called_once_with()
    assert len(warnings_from_tracing(caplog)) == len(failing)
    assert SECRET_ERROR not in caplog.text


def test_none_observation_is_ignored(constructor, caplog):
    caplog.set_level(logging.DEBUG)

    tracing.end_observation(None, metadata={}, error=RuntimeError(SECRET_ERROR))

    constructor.assert_not_called()
    assert warnings_from_tracing(caplog) == []


# Content privacy


def test_helpers_have_no_content_parameters():
    for helper in (tracing.start_observation, tracing.end_observation):
        parameters = inspect.signature(helper).parameters

        assert "input" not in parameters
        assert "output" not in parameters


# The helpers forward the metadata they are given, so what callers pass
# matters. These check the gateway, the only caller.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud_fails", [False, True])
async def test_gateway_sends_no_content_to_langfuse(monkeypatch, constructor, cloud_fails, caplog):
    response = SimpleNamespace(
        model="test-model",
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=SECRET_OUTPUT),
            )
        ],
        _hidden_params={"custom_llm_provider": "gemini"},
    )
    router = MagicMock()
    router.acompletion = AsyncMock(
        return_value=response,
        side_effect=RuntimeError(SECRET_ERROR) if cloud_fails else None,
    )
    local = AsyncMock(
        return_value={
            "content": SECRET_OUTPUT,
            "provider": "ollama",
            "model": "local-model",
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "total_tokens": 3,
            },
        }
    )
    monkeypatch.setattr(gateway, "get_router", lambda: router)
    monkeypatch.setattr(gateway, "generate_local", local)
    monkeypatch.setattr(settings, "ollama_fallback_enabled", True)

    result = await gateway.generate([{"role": "user", "content": SECRET_PROMPT}], task="t")

    assert result["content"] == SECRET_OUTPUT
    client = constructor.return_value
    client.start_observation.assert_called_once()
    recorded = repr(client.mock_calls)

    for secret in (SECRET_PROMPT, SECRET_OUTPUT, SECRET_ERROR):
        assert secret not in recorded

    # Ensure sensitive content is not leaked into application logs either.
    assert SECRET_PROMPT not in caplog.text
    assert SECRET_OUTPUT not in caplog.text
    assert SECRET_ERROR not in caplog.text

    # Keyword arguments only: token counts use "input" and "output" dict keys.
    assert "input=" not in recorded
    assert "output=" not in recorded
