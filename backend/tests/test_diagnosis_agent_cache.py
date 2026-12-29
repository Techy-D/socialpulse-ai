"""Caching tests for the diagnosis agent. No LLM or network calls."""

import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.llm.agents import diagnosis_agent as agent
from app.services.llm_response_cache import CachedLLMResponse, MemoryLLMResponseCache

DIAGNOSIS = {
    "observed_performance": {"engagement_rate": 0.021},
    "benchmark": {"engagement_rate": 0.034},
    "explaining_factors": ["late posting"],
    "evidence": ["fewer likes"],
    "corrective_actions": ["post earlier"],
    "confidence_indicator": "low",
}


def output(**overrides):
    data = {
        "summary": "Engagement was lower.",
        "explaining_factors": [{"source_id": "factor_1", "explanation": "Late."}],
        "evidence": [{"source_id": "evidence_1", "explanation": "Likes."}],
        "corrective_actions": [{"source_id": "action_1", "explanation": "Earlier."}],
        "confidence_indicator": "low",
    }
    data.update(overrides)
    return json.dumps(data)


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    mock = AsyncMock(
        return_value={
            "content": output(),
            "provider": "gemini",
            "model": "test-model",
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }
    )
    monkeypatch.setattr(agent, "generate", mock)
    return mock


@pytest.fixture
def cache():
    memory = MemoryLLMResponseCache()
    for name in ("get", "set", "delete"):
        setattr(memory, name, MagicMock(wraps=getattr(memory, name)))
    return memory


async def run(cache, workspace_id, **kwargs):
    return await agent.generate_diagnosis_explanation(
        DIAGNOSIS, workspace_id=workspace_id, cache=cache, **kwargs
    )


@pytest.mark.asyncio
async def test_miss_stores_then_hit_skips_gateway(gateway, cache, monkeypatch):
    check = MagicMock(wraps=agent._check_against_source)
    monkeypatch.setattr(agent, "_check_against_source", check)
    workspace_id = uuid4()

    first = await run(cache, workspace_id)
    second = await run(cache, workspace_id)

    assert first == second
    gateway.assert_awaited_once()
    cache.set.assert_called_once()
    # The source check runs on the hit as well as the fresh response.
    assert check.call_count == 2


@pytest.mark.asyncio
async def test_workspaces_are_isolated(gateway, cache):
    await run(cache, uuid4())
    await run(cache, uuid4())

    assert gateway.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workspace_id", "provider"),
    [(None, "cloud"), ("not-a-uuid", "cloud"), (uuid4(), "ollama")],
)
async def test_bypass(gateway, cache, workspace_id, provider):
    await run(cache, workspace_id, provider=provider)
    await run(cache, workspace_id, provider=provider)

    assert gateway.await_count == 2
    cache.get.assert_not_called()
    cache.set.assert_not_called()


@pytest.mark.asyncio
async def test_no_cache(gateway):
    await run(None, uuid4())
    await run(None, uuid4())

    assert gateway.await_count == 2


@pytest.mark.asyncio
async def test_ollama_fallback_is_not_cached(gateway, cache):
    gateway.return_value["provider"] = "ollama"

    await run(cache, uuid4())

    cache.set.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        output(evidence=[{"source_id": "evidence_9", "explanation": "Invented."}]),
        output(confidence_indicator="high"),
    ],
)
async def test_invalid_entry_is_deleted_and_regenerated(gateway, cache, bad):
    workspace_id = uuid4()
    await run(cache, workspace_id)
    key = cache.set.call_args.args[1]
    cache.set(
        workspace_id,
        key,
        CachedLLMResponse(content=bad, provider="gemini", model="test-model"),
        task=agent.TASK,
        prompt_version=agent.PROMPT_VERSION,
    )

    result = await run(cache, workspace_id)

    assert result.confidence_indicator == "low"
    assert gateway.await_count == 2
    cache.delete.assert_called_once_with(workspace_id, key)
    assert cache.get(workspace_id, key).content == output()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["get", "set", "delete"])
async def test_cache_failures_are_not_fatal(gateway, failing):
    cache = MagicMock()
    # An invalid entry, so that delete is reached too.
    cache.get.return_value = CachedLLMResponse(
        content="not json", provider="gemini", model="test-model"
    )
    getattr(cache, failing).side_effect = RuntimeError("cache down")

    result = await run(cache, uuid4())

    assert result.summary == "Engagement was lower."
    gateway.assert_awaited_once()
