from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.llm import gateway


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
