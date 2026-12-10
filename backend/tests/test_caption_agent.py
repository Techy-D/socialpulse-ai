
from unittest.mock import AsyncMock

import pytest

from app.llm.agents import caption_agent


@pytest.mark.asyncio
async def test_caption_agent_uses_versioned_prompt(monkeypatch):
    mock_generate = AsyncMock(
        return_value={
            "content": '{"caption": "Handmade with love!"}',
            "provider": "ollama",
            "model": "phi3:latest",
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 12,
                "total_tokens": 22,
            },
        }
    )

    monkeypatch.setattr(caption_agent, "generate", mock_generate)

    result = await caption_agent.generate_caption(
        "handmade jewellery",
        "Write an Instagram caption.",
        provider="ollama",
    )

    assert result["provider"] == "ollama"

    call_args = mock_generate.await_args
    messages = call_args.args[0]

    assert messages[0]["role"] == "system"
    assert "handmade jewellery" in messages[0]["content"]
    assert messages[1]["content"] == "Write an Instagram caption."

    assert call_args.kwargs["provider"] == "ollama"
    assert call_args.kwargs["response_model"] is not None


@pytest.mark.asyncio
async def test_caption_agent_defaults_to_cloud(monkeypatch):
    mock_generate = AsyncMock(return_value={"provider": "gemini"})

    monkeypatch.setattr(caption_agent, "generate", mock_generate)

    await caption_agent.generate_caption(
        "crochet products",
        "Write a caption.",
    )

    assert mock_generate.await_args.kwargs["provider"] == "cloud"
