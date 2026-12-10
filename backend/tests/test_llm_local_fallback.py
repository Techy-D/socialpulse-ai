
from unittest.mock import AsyncMock

import pytest

from app.llm import gateway


@pytest.mark.asyncio
async def test_cloud_failure_uses_local_fallback(monkeypatch):
    cloud_router = AsyncMock()
    cloud_router.acompletion.side_effect = RuntimeError("Cloud unavailable")

    local_mock = AsyncMock(
        return_value={
            "content": '{"caption": "Made with love!"}',
            "provider": "ollama",
            "model": "phi3:latest",
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 12,
                "total_tokens": 22,
            },
        }
    )

    monkeypatch.setattr(gateway, "get_router", lambda: cloud_router)
    monkeypatch.setattr(gateway, "generate_local", local_mock)
    monkeypatch.setattr(gateway.settings, "ollama_fallback_enabled", True)

    result = await gateway.generate(
        [{"role": "user", "content": "Write a caption."}],
        task="caption_generation",
    )

    assert result["provider"] == "ollama"
    assert result["model"] == "phi3:latest"
    local_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_cloud_failure_without_fallback_raises(monkeypatch):
    cloud_router = AsyncMock()
    cloud_router.acompletion.side_effect = RuntimeError("Cloud unavailable")

    local_mock = AsyncMock()

    monkeypatch.setattr(gateway, "get_router", lambda: cloud_router)
    monkeypatch.setattr(gateway, "generate_local", local_mock)

    with pytest.raises(RuntimeError, match="Cloud unavailable"):
        await gateway.generate(
            [{"role": "user", "content": "Write a caption."}],
            fallback_to_local=False,
        )

    local_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_local_fallback_raises(monkeypatch):
    cloud_router = AsyncMock()
    cloud_router.acompletion.side_effect = RuntimeError("Cloud unavailable")

    local_mock = AsyncMock()

    monkeypatch.setattr(gateway, "get_router", lambda: cloud_router)
    monkeypatch.setattr(gateway, "generate_local", local_mock)
    monkeypatch.setattr(gateway.settings, "ollama_fallback_enabled", False)

    with pytest.raises(RuntimeError, match="Cloud unavailable"):
        await gateway.generate(
            [{"role": "user", "content": "Write a caption."}],
        )

    local_mock.assert_not_awaited()
