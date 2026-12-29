"""Caching tests for the content-generation agent. No LLM or network calls."""

import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.llm.agents import content_generation_agent as agent
from app.llm.schemas.content_generation import ContentGenerationRequest
from app.services.llm_response_cache import CachedLLMResponse, MemoryLLMResponseCache

CONTENT = json.dumps(
    {
        "instagram": {
            "caption": "Handmade with love",
            "hashtags": ["#Handmade"],
            "call_to_action": "Shop now",
        },
        "youtube": {
            "title": "Handmade Jewellery Ideas",
            "script": "Discover beautiful handmade jewellery.",
            "description": "Explore our handmade collection.",
        },
        "linkedin": {
            "post": "Handmade creativity brings unique value.",
            "hashtags": ["#SmallBusiness"],
            "call_to_action": "Connect with us",
        },
    }
)
USAGE = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}


def make_request():
    return ContentGenerationRequest(
        brand_profile={
            "brand_name": "Vivid Artworks",
            "industry": "Handmade products",
            "tone": "Friendly",
            "target_audience": "Gift buyers",
            "keywords": ["handmade"],
            "forbidden_claims": [],
        },
        topic="Handmade jewellery",
        user_request="Create promotional content.",
        trend_insights=[],
        performance_insights=[],
    )


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    mock = AsyncMock(
        return_value={
            "content": CONTENT,
            "provider": "gemini",
            "model": "test-model",
            "usage": dict(USAGE),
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
    return await agent.generate_content_drafts(
        make_request(), workspace_id=workspace_id, cache=cache, **kwargs
    )


@pytest.mark.asyncio
async def test_miss_stores_then_hit_rebuilds_envelope(gateway, cache):
    workspace_id = uuid4()

    first = await run(cache, workspace_id)
    second = await run(cache, workspace_id)

    assert first is gateway.return_value
    assert second == {
        "content": CONTENT,
        "provider": "gemini",
        "model": "test-model",
        "usage": USAGE,
    }
    gateway.assert_awaited_once()
    cache.set.assert_called_once()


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
async def test_invalid_fresh_output_is_returned_but_not_cached(gateway, cache):
    gateway.return_value["content"] = "not json"

    response = await run(cache, uuid4())

    assert response is gateway.return_value
    cache.set.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_entry_is_deleted_and_regenerated(gateway, cache):
    workspace_id = uuid4()
    await run(cache, workspace_id)
    key = cache.set.call_args.args[1]
    cache.set(
        workspace_id,
        key,
        CachedLLMResponse(content="{}", provider="gemini", model="test-model"),
        task=agent.TASK,
        prompt_version=agent.PROMPT_VERSION,
    )

    response = await run(cache, workspace_id)

    assert response["content"] == CONTENT
    assert gateway.await_count == 2
    cache.delete.assert_called_once_with(workspace_id, key)
    assert cache.get(workspace_id, key).content == CONTENT


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["get", "set", "delete"])
async def test_cache_failures_are_not_fatal(gateway, failing):
    cache = MagicMock()
    # An invalid entry, so that delete is reached too.
    cache.get.return_value = CachedLLMResponse(content="{}", provider="gemini", model="test-model")
    getattr(cache, failing).side_effect = RuntimeError("cache down")

    response = await run(cache, uuid4())

    assert response["content"] == CONTENT
    gateway.assert_awaited_once()
