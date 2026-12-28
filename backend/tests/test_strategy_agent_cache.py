"""Caching behaviour of the Strategy Agent.

The response schema is replaced by a small stand-in, so these tests cover the
cache flow. The real schema and check_against() have their own tests.
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from app.llm.agents import strategy_agent
from app.services.llm_response_cache import (
    CachedLLMResponse,
    MemoryLLMResponseCache,
)

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"
GOOD = json.dumps({"finding_id": "f1", "text": "SECRET-GENERATED-TEXT"})
BAD_CONTENT = [
    "not json",
    "{}",
    json.dumps({"finding_id": "invented", "text": "x"}),
]


class FakeExplanation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str
    text: str

    def check_against(self, data):
        if self.finding_id not in data["ids"]:
            raise ValueError("source mismatch")
        return self


class FakeAnalysis:
    def __init__(self, ids=("f1",)):
        self.ids = list(ids)

    def to_dict(self):
        return {"ids": self.ids}


class RecordingCache(MemoryLLMResponseCache):
    def __init__(self):
        super().__init__()
        self.sets = []
        self.deletes = []

    def set(self, workspace_id, cache_key, response, **kwargs):
        self.sets.append((str(workspace_id), cache_key, response, kwargs))
        super().set(workspace_id, cache_key, response, **kwargs)

    def delete(self, workspace_id, cache_key):
        self.deletes.append((str(workspace_id), cache_key))
        super().delete(workspace_id, cache_key)


class BrokenCache(RecordingCache):
    def __init__(self, broken):
        super().__init__()
        self.broken = broken

    def _check(self, operation):
        if operation in self.broken:
            raise RuntimeError(f"SECRET-ERROR {WS_A}")

    def get(self, *args):
        self._check("get")
        return super().get(*args)

    def set(self, *args, **kwargs):
        self._check("set")
        super().set(*args, **kwargs)

    def delete(self, *args):
        self._check("delete")
        super().delete(*args)


def gateway_result(content=GOOD, provider="gemini"):
    return {
        "content": content,
        "provider": provider,
        "model": "test-model",
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        },
    }


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    mock = AsyncMock(return_value=gateway_result())
    monkeypatch.setattr(strategy_agent, "generate", mock)
    monkeypatch.setattr(strategy_agent, "StrategyExplanation", FakeExplanation)
    return mock


@pytest.fixture(autouse=True)
def prompt_builder(monkeypatch):
    def build_messages(name, user_request, **variables):
        return [
            {"role": "system", "content": f"{name} {variables['analysis_json']}"},
            {"role": "user", "content": user_request},
        ]

    mock = MagicMock(side_effect=build_messages)
    monkeypatch.setattr(strategy_agent, "build_prompt_messages", mock)
    return mock


@pytest.fixture(autouse=True)
def supabase_factory(monkeypatch):
    # Autouse, so no test can create a real Supabase client.
    mock = MagicMock()
    monkeypatch.setattr(strategy_agent, "get_supabase_client", mock)
    return mock


@pytest.fixture
def cache():
    return RecordingCache()


async def explain(cache=None, workspace_id=WS_A, analysis=None, **kwargs):
    return await strategy_agent.generate_strategy_explanation(
        analysis or FakeAnalysis(),
        workspace_id=workspace_id,
        cache=cache,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_miss_generates_and_stores(gateway, cache):
    result = await explain(cache)

    assert result.finding_id == "f1"
    gateway.assert_awaited_once()
    assert gateway.await_args.kwargs == {
        "task": "strategy_explanation",
        "provider": "cloud",
        "response_model": FakeExplanation,
        "model": strategy_agent.PRIMARY_MODEL,
    }
    workspace, _, stored, options = cache.sets[0]
    assert workspace == WS_A
    assert stored == CachedLLMResponse(
        content=GOOD,
        provider="gemini",
        model="test-model",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
    )
    assert options == {"task": "strategy_explanation", "prompt_version": "v1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_loader_and_cache_get_the_configured_version(
    prompt_builder, cache, monkeypatch, version
):
    monkeypatch.setattr(strategy_agent, "PROMPT_VERSION", version)

    await explain(cache)

    prompt_builder.assert_called_once()
    assert prompt_builder.call_args.args[0] == "strategy_explanation"
    assert prompt_builder.call_args.kwargs["version"] == version
    assert cache.sets[0][3]["prompt_version"] == version


@pytest.mark.asyncio
async def test_hit_skips_the_gateway(gateway, cache):
    first = await explain(cache)
    second = await explain(cache)

    assert second == first
    gateway.assert_awaited_once()
    assert len(cache.sets) == 1


@pytest.mark.asyncio
async def test_workspaces_are_isolated(gateway, cache):
    await explain(cache, WS_A)
    await explain(cache, WS_B)

    assert gateway.await_count == 2
    assert [entry[0] for entry in cache.sets] == [WS_A, WS_B]


@pytest.mark.asyncio
async def test_prompt_version_changes_identity(gateway, cache, monkeypatch):
    await explain(cache)
    monkeypatch.setattr(strategy_agent, "PROMPT_VERSION", "v2")
    await explain(cache)

    assert gateway.await_count == 2
    assert cache.sets[0][1] != cache.sets[1][1]


@pytest.mark.asyncio
async def test_changed_analysis_misses(gateway, cache):
    await explain(cache)
    await explain(cache, analysis=FakeAnalysis(["f1", "f2"]))

    assert gateway.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("content", BAD_CONTENT)
async def test_bad_entry_is_deleted_and_regenerated(gateway, cache, content):
    await explain(cache)
    _, key, _, options = cache.sets[0]
    cache.set(
        WS_A,
        key,
        CachedLLMResponse(content=content, provider="gemini", model="m"),
        **options,
    )

    result = await explain(cache)

    assert result.finding_id == "f1"
    assert gateway.await_count == 2
    assert cache.deletes == [(WS_A, key)]
    assert cache.get(WS_A, key).content == GOOD


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "error"),
    [
        (BAD_CONTENT[0], ValidationError),
        (BAD_CONTENT[1], ValidationError),
        (BAD_CONTENT[2], ValueError),
    ],
)
async def test_invalid_response_raises_and_is_not_stored(gateway, cache, content, error):
    gateway.return_value = gateway_result(content)

    with pytest.raises(error):
        await explain(cache)

    assert cache.sets == []


@pytest.mark.asyncio
async def test_gateway_error_propagates(gateway, cache):
    gateway.side_effect = RuntimeError("generation failed")

    with pytest.raises(RuntimeError, match="generation failed"):
        await explain(cache)

    assert cache.sets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [{"get"}, {"set"}, {"get", "set"}])
async def test_cache_failure_does_not_break_generation(gateway, broken):
    result = await explain(BrokenCache(broken))

    assert result.finding_id == "f1"
    gateway.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_failure_still_regenerates(gateway):
    cache = BrokenCache({"delete"})
    await explain(cache)
    _, key, _, options = cache.sets[0]
    cache.set(
        WS_A,
        key,
        CachedLLMResponse(content="not json", provider="gemini", model="m"),
        **options,
    )

    result = await explain(cache)

    assert result.finding_id == "f1"
    assert gateway.await_count == 2


@pytest.mark.asyncio
async def test_client_initialisation_failure(gateway, supabase_factory):
    supabase_factory.side_effect = RuntimeError("not configured")

    result = await explain()

    assert result.finding_id == "f1"
    gateway.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_cache_uses_the_supabase_client(
    gateway, supabase_factory, cache, monkeypatch
):
    factory = MagicMock(return_value=cache)
    monkeypatch.setattr(strategy_agent, "SupabaseLLMResponseCache", factory)

    await explain()
    await explain()

    factory.assert_called_with(supabase_factory.return_value)
    gateway.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_id", [None, "", "not-a-uuid", 123])
async def test_missing_or_invalid_workspace_bypasses_cache(
    gateway, supabase_factory, cache, workspace_id
):
    await explain(cache, workspace_id)
    await explain(None, workspace_id)

    assert gateway.await_count == 2
    assert cache.sets == []
    supabase_factory.assert_not_called()


@pytest.mark.asyncio
async def test_existing_call_signature_still_works(gateway, supabase_factory):
    result = await strategy_agent.generate_strategy_explanation(FakeAnalysis())

    assert result.finding_id == "f1"
    supabase_factory.assert_not_called()


@pytest.mark.asyncio
async def test_ollama_provider_bypasses_cache(gateway, cache, supabase_factory):
    gateway.return_value = gateway_result(provider="ollama")

    await explain(cache, provider="ollama")
    await explain(None, provider="ollama")

    assert gateway.await_count == 2
    assert cache.sets == []
    supabase_factory.assert_not_called()


@pytest.mark.asyncio
async def test_local_fallback_is_not_stored(gateway, cache):
    gateway.return_value = gateway_result(provider="ollama")

    await explain(cache)
    await explain(cache)

    assert gateway.await_count == 2
    assert cache.sets == []


@pytest.mark.asyncio
async def test_cache_logs_are_private(caplog):
    caplog.set_level(logging.DEBUG)

    await explain(BrokenCache({"get", "set"}))

    assert caplog.records
    logged = caplog.text + "".join(str(record.__dict__) for record in caplog.records)
    for secret in ("SECRET-ERROR", "SECRET-GENERATED-TEXT", WS_A):
        assert secret not in logged
