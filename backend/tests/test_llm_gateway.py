from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.llm import gateway
from app.llm.errors import (
    LLMTokenLimitError,
    OutputTruncatedError,
    TokenBudgetExceededError,
)
from app.llm.router import PRIMARY_MODEL, VISION_MODEL


@pytest.mark.asyncio
async def test_generate_returns_content_and_usage(monkeypatch):
    """The gateway should return AI content and token usage."""

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Hello from SocialPulse!"))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        model="test-model",
        _hidden_params={"custom_llm_provider": "test-provider"},
    )

    fake_router = SimpleNamespace(acompletion=AsyncMock(return_value=fake_response))

    monkeypatch.setattr(gateway, "get_router", lambda: fake_router)

    result = await gateway.generate(
        [{"role": "user", "content": "Hello"}],
        task="test",
    )

    assert result["content"] == "Hello from SocialPulse!"
    assert result["provider"] == "test-provider"
    assert result["model"] == "test-model"
    assert result["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }

    fake_router.acompletion.assert_awaited_once()


@pytest.mark.asyncio
async def test_generate_logs_usage(monkeypatch, caplog):
    """The gateway should log provider and token usage."""

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Test response"))],
        usage=SimpleNamespace(
            prompt_tokens=8,
            completion_tokens=4,
            total_tokens=12,
        ),
        model="test-model",
        _hidden_params={"custom_llm_provider": "test-provider"},
    )

    fake_router = SimpleNamespace(acompletion=AsyncMock(return_value=fake_response))

    monkeypatch.setattr(gateway, "get_router", lambda: fake_router)

    with caplog.at_level("INFO"):
        await gateway.generate(
            [{"role": "user", "content": "Test"}],
            task="logging-test",
        )

    assert "LLM request completed" in caplog.text

    record = next(record for record in caplog.records if record.message == "LLM request completed")

    assert record.task == "logging-test"
    assert record.provider == "test-provider"
    assert record.prompt_tokens == 8
    assert record.completion_tokens == 4
    assert record.total_tokens == 12


def test_router_has_correct_fallback_configuration():
    """Verify text fallbacks and the separate vision model."""

    from app.llm.router import (
        GROQ_MODEL,
        OPENROUTER_MODEL,
        PRIMARY_MODEL,
        VISION_MODEL,
        build_router,
    )

    router = build_router()

    configured_models = {item["model_name"] for item in router.registry().all()}

    assert configured_models == {
        PRIMARY_MODEL,
        GROQ_MODEL,
        OPENROUTER_MODEL,
        VISION_MODEL,
    }

    assert router.settings().fallbacks == [
        {PRIMARY_MODEL: [GROQ_MODEL, OPENROUTER_MODEL]},
        {GROQ_MODEL: [OPENROUTER_MODEL]},
    ]


@pytest.mark.asyncio
async def test_generate_detects_groq_provider(monkeypatch):
    """Detect the provider from LiteLLM's routed model metadata."""

    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="GROQ FALLBACK WORKED"))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        model="openai/gpt-oss-120b",
        _hidden_params={
            "litellm_model_name": "groq/openai/gpt-oss-120b",
            "model_id": "test-deployment",
        },
    )

    mock_router = SimpleNamespace(acompletion=AsyncMock(return_value=response))

    monkeypatch.setattr(gateway, "get_router", lambda: mock_router)

    result = await gateway.generate([{"role": "user", "content": "Test provider detection"}])

    assert result["provider"] == "groq"
    assert result["model"] == "openai/gpt-oss-120b"
    assert result["content"] == "GROQ FALLBACK WORKED"


# --- Completion token limit ---------------------------------------------------

MESSAGES = [{"role": "user", "content": "Hello"}]
LIMIT = 100

_DEFAULT_USAGE = object()


class _Answer(BaseModel):
    text: str


def _usage(completion_tokens):
    return SimpleNamespace(
        prompt_tokens=10,
        completion_tokens=completion_tokens,
        total_tokens=10 + completion_tokens,
    )


def _response(
    content="ok",
    *,
    usage=_DEFAULT_USAGE,
    finish_reason="stop",
    model="test-model",
):
    if usage is _DEFAULT_USAGE:
        usage = _usage(5)

    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=usage,
        model=model,
        _hidden_params={"custom_llm_provider": "test-provider"},
    )


def _install_router(monkeypatch, *, response=None, error=None):
    acompletion = AsyncMock(return_value=response, side_effect=error)
    monkeypatch.setattr(gateway, "get_router", lambda: SimpleNamespace(acompletion=acompletion))
    return acompletion


def _install_local(monkeypatch, *, error=None):
    local = AsyncMock(
        return_value={
            "content": "local",
            "provider": "ollama",
            "model": "phi3:latest",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
        side_effect=error,
    )
    monkeypatch.setattr(gateway, "generate_local", local)
    return local


@pytest.fixture(autouse=True)
def _limit_and_fallback(monkeypatch):
    monkeypatch.setattr(gateway.settings, "llm_max_completion_tokens", LIMIT)
    monkeypatch.setattr(gateway.settings, "ollama_fallback_enabled", True)


def test_errors_are_exported_from_gateway():
    assert gateway.TokenBudgetExceededError is TokenBudgetExceededError
    assert issubclass(TokenBudgetExceededError, LLMTokenLimitError)
    assert issubclass(OutputTruncatedError, LLMTokenLimitError)


@pytest.mark.asyncio
async def test_completion_limit_is_passed_to_cloud_router(monkeypatch):
    monkeypatch.setattr(gateway.settings, "llm_max_completion_tokens", 321)
    acompletion = _install_router(monkeypatch, response=_response())

    await gateway.generate(MESSAGES, task="limit-test")

    acompletion.assert_awaited_once_with(
        model=PRIMARY_MODEL,
        messages=MESSAGES,
        max_completion_tokens=321,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_tokens", [0, LIMIT - 1, LIMIT])
async def test_usage_at_or_below_limit_succeeds(monkeypatch, completion_tokens):
    _install_router(monkeypatch, response=_response(usage=_usage(completion_tokens)))

    result = await gateway.generate(MESSAGES)

    assert result["usage"]["completion_tokens"] == completion_tokens


@pytest.mark.asyncio
async def test_usage_above_limit_raises_budget_error(monkeypatch):
    acompletion = _install_router(monkeypatch, response=_response(usage=_usage(LIMIT + 1)))
    local = _install_local(monkeypatch)

    with pytest.raises(TokenBudgetExceededError) as exc_info:
        await gateway.generate(MESSAGES, task="over-budget")

    error = exc_info.value
    assert error.task == "over-budget"
    assert error.limit == LIMIT
    assert error.completion_tokens == LIMIT + 1
    assert error.provider == "test-provider"
    assert error.model == "test-model"
    assert str(LIMIT + 1) in str(error) and str(LIMIT) in str(error)
    acompletion.assert_awaited_once()
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_dict_shaped_usage_is_supported(monkeypatch):
    usage = {"prompt_tokens": 10, "completion_tokens": LIMIT, "total_tokens": LIMIT + 10}
    _install_router(monkeypatch, response=_response(usage=usage))

    result = await gateway.generate(MESSAGES)

    assert result["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": LIMIT,
        "total_tokens": LIMIT + 10,
    }


@pytest.mark.asyncio
async def test_dict_shaped_usage_over_limit_raises(monkeypatch):
    usage = {"prompt_tokens": 10, "completion_tokens": LIMIT + 1, "total_tokens": LIMIT + 11}
    _install_router(monkeypatch, response=_response(usage=usage))

    with pytest.raises(TokenBudgetExceededError):
        await gateway.generate(MESSAGES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        SimpleNamespace(),
        SimpleNamespace(prompt_tokens=None, completion_tokens=None, total_tokens=None),
        {"prompt_tokens": "10", "completion_tokens": "5", "total_tokens": "15"},
    ],
)
async def test_missing_usage_does_not_crash(monkeypatch, usage):
    monkeypatch.setattr(gateway.settings, "llm_max_completion_tokens", 1)
    _install_router(monkeypatch, response=_response(usage=usage))

    result = await gateway.generate(MESSAGES)

    assert result["content"] == "ok"
    assert result["usage"] == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }


@pytest.mark.asyncio
async def test_missing_usage_logs_warning_without_content(monkeypatch, caplog):
    _install_router(monkeypatch, response=_response(content="SECRET-CONTENT", usage=None))

    with caplog.at_level("INFO"):
        await gateway.generate([{"role": "user", "content": "SECRET-PROMPT"}])

    assert "token budget not verified" in caplog.text
    assert "SECRET-CONTENT" not in caplog.text
    assert "SECRET-PROMPT" not in caplog.text


@pytest.mark.asyncio
async def test_truncated_response_raises_truncation_error(monkeypatch):
    acompletion = _install_router(
        monkeypatch,
        response=_response(
            content='{"text": "unfinis',
            usage=_usage(LIMIT),
            finish_reason="length",
        ),
    )
    local = _install_local(monkeypatch)

    with pytest.raises(OutputTruncatedError) as exc_info:
        await gateway.generate(MESSAGES, task="truncated", response_model=_Answer)

    error = exc_info.value
    assert error.task == "truncated"
    assert error.limit == LIMIT
    assert error.completion_tokens == LIMIT
    assert error.provider == "test-provider"
    assert error.model == "test-model"
    acompletion.assert_awaited_once()
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_truncated_plain_text_also_raises(monkeypatch):
    _install_router(monkeypatch, response=_response(usage=None, finish_reason="length"))

    with pytest.raises(OutputTruncatedError) as exc_info:
        await gateway.generate(MESSAGES)

    assert exc_info.value.completion_tokens is None


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["stop", None, "tool_calls"])
async def test_other_finish_reasons_are_not_truncation(monkeypatch, finish_reason):
    _install_router(
        monkeypatch,
        response=_response(content='{"text": "done"}', finish_reason=finish_reason),
    )

    result = await gateway.generate(MESSAGES, response_model=_Answer)

    assert result["content"] == '{"text": "done"}'


@pytest.mark.asyncio
async def test_budget_error_takes_precedence_over_truncation(monkeypatch):
    _install_router(
        monkeypatch,
        response=_response(usage=_usage(LIMIT + 1), finish_reason="length"),
    )

    with pytest.raises(TokenBudgetExceededError):
        await gateway.generate(MESSAGES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("completion_tokens", "finish_reason", "error_type"),
    [
        (LIMIT + 1, "stop", TokenBudgetExceededError),
        (LIMIT, "length", OutputTruncatedError),
    ],
)
async def test_token_limit_errors_never_use_local_fallback(
    monkeypatch, completion_tokens, finish_reason, error_type
):
    acompletion = _install_router(
        monkeypatch,
        response=_response(
            content='{"text": "cut',
            usage=_usage(completion_tokens),
            finish_reason=finish_reason,
        ),
    )
    local = _install_local(monkeypatch)

    with pytest.raises(error_type):
        await gateway.generate(
            MESSAGES,
            response_model=_Answer,
            fallback_to_local=True,
        )

    acompletion.assert_awaited_once()
    local.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("completion_tokens", "finish_reason"),
    [(LIMIT + 1, "stop"), (LIMIT, "length")],
)
async def test_token_limit_errors_do_not_log_content(
    monkeypatch, caplog, completion_tokens, finish_reason
):
    _install_router(
        monkeypatch,
        response=_response(
            content="SECRET-CONTENT",
            usage=_usage(completion_tokens),
            finish_reason=finish_reason,
        ),
    )

    with caplog.at_level("INFO"), pytest.raises(LLMTokenLimitError) as exc_info:
        await gateway.generate([{"role": "user", "content": "SECRET-PROMPT"}])

    assert "SECRET-CONTENT" not in caplog.text
    assert "SECRET-PROMPT" not in caplog.text
    assert "SECRET-CONTENT" not in str(exc_info.value)
    assert "SECRET-PROMPT" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_provider_error_still_falls_back_to_local(monkeypatch):
    _install_router(monkeypatch, error=RuntimeError("provider down"))
    local = _install_local(monkeypatch)

    result = await gateway.generate(MESSAGES, task="fallback-test", response_model=_Answer)

    assert result["provider"] == "ollama"
    local.assert_awaited_once_with(
        MESSAGES,
        task="fallback-test",
        response_model=_Answer,
        timeout_seconds=600,
    )


@pytest.mark.asyncio
async def test_provider_error_raises_when_fallback_disabled_in_settings(monkeypatch):
    monkeypatch.setattr(gateway.settings, "ollama_fallback_enabled", False)
    _install_router(monkeypatch, error=RuntimeError("provider down"))
    local = _install_local(monkeypatch)

    with pytest.raises(RuntimeError, match="provider down"):
        await gateway.generate(MESSAGES)

    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_error_raises_when_fallback_disabled_by_caller(monkeypatch):
    _install_router(monkeypatch, error=RuntimeError("provider down"))
    local = _install_local(monkeypatch)

    with pytest.raises(RuntimeError, match="provider down"):
        await gateway.generate(MESSAGES, fallback_to_local=False)

    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_schema_validation_failure_still_falls_back_to_local(monkeypatch):
    _install_router(monkeypatch, response=_response(content="not json"))
    local = _install_local(monkeypatch)

    result = await gateway.generate(MESSAGES, response_model=_Answer)

    assert result["provider"] == "ollama"
    local.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_truncation_during_fallback_propagates(monkeypatch):
    _install_router(monkeypatch, error=RuntimeError("provider down"))
    error = OutputTruncatedError(task="t", limit=LIMIT, provider="ollama", model="phi3:latest")
    local = _install_local(monkeypatch, error=error)

    with pytest.raises(OutputTruncatedError):
        await gateway.generate(MESSAGES, task="t")

    local.assert_awaited_once()


@pytest.mark.asyncio
async def test_ollama_provider_delegates_to_local_and_skips_cloud(monkeypatch):
    acompletion = _install_router(monkeypatch, response=_response())
    local = _install_local(monkeypatch)

    result = await gateway.generate(
        MESSAGES,
        task="local-test",
        provider="ollama",
        response_model=_Answer,
    )

    assert result["provider"] == "ollama"
    local.assert_awaited_once_with(
        MESSAGES,
        task="local-test",
        response_model=_Answer,
        timeout_seconds=600,
    )
    acompletion.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_local_timeout_is_forwarded_to_provider(monkeypatch):
    local = _install_local(monkeypatch)

    await gateway.generate(
        MESSAGES,
        provider="ollama",
        local_timeout_seconds=37,
    )

    local.assert_awaited_once_with(
        MESSAGES,
        task="general",
        response_model=None,
        timeout_seconds=37,
    )


@pytest.mark.asyncio
async def test_invalid_provider_still_rejected():
    with pytest.raises(ValueError, match="provider must be"):
        await gateway.generate(MESSAGES, provider="other")


@pytest.mark.asyncio
async def test_image_analysis_style_call_never_uses_local_fallback(monkeypatch):
    acompletion = _install_router(monkeypatch, error=RuntimeError("vision down"))
    local = _install_local(monkeypatch)

    with pytest.raises(RuntimeError, match="vision down"):
        await gateway.generate(
            MESSAGES,
            task="image_analysis",
            response_model=_Answer,
            fallback_to_local=False,
            model=VISION_MODEL,
        )

    acompletion.assert_awaited_once_with(
        model=VISION_MODEL,
        messages=MESSAGES,
        max_completion_tokens=LIMIT,
    )
    local.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("completion_tokens", "finish_reason", "error_type"),
    [
        (LIMIT + 1, "stop", TokenBudgetExceededError),
        (LIMIT, "length", OutputTruncatedError),
    ],
)
async def test_image_analysis_style_call_token_limit_errors(
    monkeypatch, completion_tokens, finish_reason, error_type
):
    _install_router(
        monkeypatch,
        response=_response(usage=_usage(completion_tokens), finish_reason=finish_reason),
    )
    local = _install_local(monkeypatch)

    with pytest.raises(error_type):
        await gateway.generate(
            MESSAGES,
            task="image_analysis",
            fallback_to_local=False,
            model=VISION_MODEL,
        )

    local.assert_not_awaited()


# --- Configuration -------------------------------------------------------------


def test_completion_limit_setting_has_default(monkeypatch):
    monkeypatch.delenv("LLM_MAX_COMPLETION_TOKENS", raising=False)

    assert Settings(_env_file=None).llm_max_completion_tokens == 4096


@pytest.mark.parametrize("value", [1, 4096, 65536])
def test_completion_limit_setting_accepts_valid_values(value):
    assert Settings(_env_file=None, llm_max_completion_tokens=value).llm_max_completion_tokens == (
        value
    )


@pytest.mark.parametrize("value", [0, -1, 65537])
def test_completion_limit_setting_rejects_out_of_range_values(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_max_completion_tokens=value)


@pytest.mark.parametrize("value", ["0", "65537", "not-a-number"])
def test_completion_limit_setting_rejects_invalid_environment_values(monkeypatch, value):
    monkeypatch.setenv("LLM_MAX_COMPLETION_TOKENS", value)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
