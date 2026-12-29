"""Cache integration tests for the Trend Explanation Agent.

The gateway and the cache are fakes, so no LLM, network or database is used.
The prompt loader and ``build_cache_key`` are the real ones.
"""

import copy
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from app.llm.agents import trend_explanation_agent as agent
from app.llm.router import PRIMARY_MODEL
from app.llm.schemas.trend_explanation import TrendExplanation
from app.nlp.trend_models import TrendClassification
from app.nlp.trend_sentiment import DISTRIBUTION_LABELS
from app.services.llm_response_cache import CachedLLMResponse, build_cache_key

pytestmark = pytest.mark.asyncio

WORKSPACE_ID = "3f2b6c1a-8d4e-4f7a-9b2c-1e5d7a9c0b34"
MAX_TOKENS = 1234
RISK_REASON = "Negative reactions make up 33.3% of confident reactions."
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


# --- Builders and fakes -------------------------------------------------------


class StubClassification(TrendClassification):
    """Passes the isinstance check and returns a controlled ``to_dict()``."""

    def __init__(self, data):
        object.__setattr__(self, "_data", data)

    def to_dict(self):
        return copy.deepcopy(self._data)


def make_classification(**overrides):
    data = {
        "query": "wireless earbuds",
        "source": "google_trends",
        "momentum": "growing",
        "quality_status": "live",
        "confidence": "high",
        "indicators": {
            "observation_count": 30,
            "early_average": 40.0,
            "recent_average": 52.0,
        },
        "reasons": ["Recent average interest is higher than the early average."],
        "warnings": [],
        "fallback_used": False,
        "classified_at": "2026-01-15T09:00:00+00:00",
        "classification_version": "1.0",
        "data_quality_score": 0.9,
        "cache_hit": False,
    }
    data.update(overrides)
    return StubClassification(data)


def make_shares(positive=0, negative=0, other=0):
    counts = dict.fromkeys(DISTRIBUTION_LABELS, 0)
    spare = next(x for x in DISTRIBUTION_LABELS if x not in ("positive", "negative"))
    counts.update({"positive": positive, "negative": negative, spare: other})
    total = sum(counts.values())
    return {
        label: {
            "count": count,
            "proportion": round(count / total, 4) if total else 0.0,
        }
        for label, count in counts.items()
    }


def make_content(with_sentiment=True, **overrides):
    data = {
        "summary": "Interest in wireless earbuds has been growing.",
        "momentum_explanation": "The momentum is growing.",
        "confidence_explanation": "Confidence is high.",
        "data_quality_explanation": "The data is live and no warnings were supplied.",
        "sentiment_explanation": None,
        "risk_explanation": None,
        "risk_level": None,
        "risk_reasons": [],
    }
    if with_sentiment:
        data.update(
            sentiment_explanation=("Of 10 analyzed items, 6 were positive and 3 were negative."),
            risk_explanation="The risk level is medium. " + RISK_REASON,
            risk_level="medium",
            risk_reasons=[RISK_REASON],
        )
    data.update(overrides)
    return json.dumps(data)


def make_entry(content):
    return CachedLLMResponse(
        content=content,
        provider="cloud",
        model=PRIMARY_MODEL,
        prompt_tokens=1,
        completion_tokens=2,
        total_tokens=3,
    )


class FakeCache:
    """In-memory cache that records calls and can be told to fail.

    ``seeded`` is returned for any key that has nothing stored under it.
    """

    def __init__(self):
        self.store = {}
        self.seeded = None
        self.fail = set()
        self.calls = []
        self.set_calls = []
        self.thread_ids = []

    def _record(self, operation, workspace_id, key):
        self.calls.append((operation, workspace_id, key))
        self.thread_ids.append(threading.get_ident())
        if operation in self.fail:
            raise RuntimeError(f"cache {operation} failed")

    def get(self, workspace_id, key):
        self._record("get", workspace_id, key)
        return self.store.get((str(workspace_id), key), self.seeded)

    def delete(self, workspace_id, key):
        self._record("delete", workspace_id, key)
        self.store.pop((str(workspace_id), key), None)
        self.seeded = None

    def set(self, workspace_id, key, entry, *, task, prompt_version):
        self._record("set", workspace_id, key)
        self.set_calls.append({"entry": entry, "task": task, "prompt_version": prompt_version})
        self.store[(str(workspace_id), key)] = entry

    @property
    def operations(self):
        return [call[0] for call in self.calls]

    def keys_read(self):
        return [key for operation, _, key in self.calls if operation == "get"]


# --- Fixtures -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    fake = SimpleNamespace(llm_max_completion_tokens=MAX_TOKENS)
    monkeypatch.setattr(agent, "settings", fake)
    return fake


@pytest.fixture
def classification():
    return make_classification()


@pytest.fixture
def sentiment():
    return {
        "keyword": "wireless earbuds",
        "total_items": 12,
        "analyzed_count": 10,
        "skipped": {"empty": 1, "too_long": 1},
        "reused_seeded_count": 4,
        "inferred_count": 6,
        "distribution": make_shares(6, 3, 1),
        "mixed": {"is_mixed": True, "count": 9, "proportion": 0.9},
        "by_source": {
            "post": make_shares(4, 2, 1),
            "comment": make_shares(2, 1, 0),
        },
        "risk": {"level": "medium", "score": 0.55, "reasons": [RISK_REASON]},
    }


@pytest.fixture
def gateway_response():
    return {
        "content": make_content(),
        "provider": "gateway-provider",
        "model": "gateway-model",
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 22,
            "total_tokens": 33,
        },
    }


@pytest.fixture
def gateway(monkeypatch, gateway_response):
    mock = AsyncMock(return_value=gateway_response)
    monkeypatch.setattr(agent, "generate", mock)
    return mock


@pytest.fixture
def cache():
    return FakeCache()


@pytest.fixture
def key_builder(monkeypatch):
    """Spy on the real key builder."""
    spy = Mock(wraps=build_cache_key)
    monkeypatch.setattr(agent, "build_cache_key", spy)
    return spy


@pytest.fixture
def explain(classification, sentiment, cache):
    """Call the agent with cacheable defaults, which a test may override."""

    async def call(**overrides):
        arguments = {
            "classification": classification,
            "sentiment": sentiment,
            "workspace_id": WORKSPACE_ID,
            "cache": cache,
        }
        arguments.update(overrides)
        return await agent.generate_trend_explanation(**arguments)

    return call


def expected(content):
    return TrendExplanation.model_validate_json(content)


# --- Miss and hit -------------------------------------------------------------


async def test_miss_calls_gateway_and_stores_validated_response(
    explain, gateway, cache, gateway_response
):
    result = await explain()

    assert result == expected(gateway_response["content"])
    gateway.assert_awaited_once()
    assert cache.operations == ["get", "set"]
    assert cache.calls[0][1:] == cache.calls[1][1:]
    assert cache.calls[0][1] == WORKSPACE_ID

    stored = cache.set_calls[0]
    assert stored["task"] == "trend_explanation"
    assert stored["prompt_version"] == "v1"
    assert stored["entry"].content == gateway_response["content"]


async def test_hit_returns_cached_content_after_checking_source(
    explain, gateway, cache, monkeypatch
):
    content = make_content(summary="This explanation came from the cache.")
    cache.seeded = make_entry(content)
    checked = []
    original = TrendExplanation.check_against

    def spy(self, payload):
        checked.append(payload)
        return original(self, payload)

    monkeypatch.setattr(TrendExplanation, "check_against", spy)

    result = await explain()

    assert result == expected(content)
    gateway.assert_not_awaited()
    assert cache.operations == ["get"]
    assert len(checked) == 1
    assert checked[0]["classification"]["query"] == "wireless earbuds"
    assert checked[0]["sentiment"]["risk"]["level"] == "medium"


async def test_stored_response_is_served_on_the_next_call(explain, gateway, cache):
    first = await explain()
    second = await explain()

    assert first == second
    gateway.assert_awaited_once()
    assert cache.operations == ["get", "set", "get"]


async def test_cache_methods_run_off_the_event_loop_thread(explain, gateway, cache):
    cache.seeded = make_entry("not json")

    await explain()

    assert cache.operations == ["get", "delete", "set"]
    assert threading.get_ident() not in cache.thread_ids


# --- Bad cached entries -------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("not json", id="not-json"),
        pytest.param('{"summary": ', id="truncated"),
        pytest.param("{}", id="missing-fields"),
        # Both are schema-valid but disagree with the source results.
        pytest.param(make_content(risk_level="high"), id="wrong-risk-level"),
        pytest.param(make_content(summary="Interest hit 999."), id="invented-number"),
    ],
)
async def test_bad_entry_is_deleted_and_replaced(
    explain, gateway, cache, gateway_response, content
):
    cache.seeded = make_entry(content)

    result = await explain()

    assert result == expected(gateway_response["content"])
    gateway.assert_awaited_once()
    assert cache.operations == ["get", "delete", "set"]
    assert len({call[1:] for call in cache.calls}) == 1
    assert cache.set_calls[0]["entry"].content == gateway_response["content"]


# --- Cache failures -----------------------------------------------------------


@pytest.mark.parametrize(
    "failing, seeded, operations",
    [
        pytest.param({"get"}, None, ["get", "set"], id="get"),
        pytest.param({"delete"}, "not json", ["get", "delete", "set"], id="delete"),
        pytest.param({"set"}, None, ["get", "set"], id="set"),
        pytest.param({"get", "delete", "set"}, "not json", ["get", "set"], id="everything"),
    ],
)
async def test_cache_failure_does_not_fail_the_call(
    explain, gateway, cache, gateway_response, failing, seeded, operations
):
    cache.fail = failing
    if seeded is not None:
        cache.seeded = make_entry(seeded)

    result = await explain()

    assert result == expected(gateway_response["content"])
    gateway.assert_awaited_once()
    assert cache.operations == operations


# --- Bypass -------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"cache": None}, id="no-cache"),
        pytest.param({"workspace_id": None}, id="no-workspace"),
        pytest.param({"workspace_id": ""}, id="empty-workspace"),
        pytest.param({"workspace_id": "not-a-uuid"}, id="invalid-workspace"),
        pytest.param({"provider": "local"}, id="non-cloud"),
    ],
)
async def test_cache_is_bypassed(explain, gateway, cache, key_builder, overrides):
    # A usable entry is waiting, so reading it by mistake would skip the gateway.
    cache.seeded = make_entry(make_content())

    await explain(**overrides)

    gateway.assert_awaited_once()
    key_builder.assert_not_called()
    assert cache.calls == []


@pytest.mark.parametrize("workspace_id", [WORKSPACE_ID, UUID(WORKSPACE_ID)])
async def test_string_and_uuid_workspace_ids_enable_caching(explain, gateway, cache, workspace_id):
    await explain(workspace_id=workspace_id)

    assert cache.operations == ["get", "set"]
    assert all(call[1] == workspace_id for call in cache.calls)


# --- Cache key ----------------------------------------------------------------


async def test_key_is_built_from_the_request(explain, gateway, cache, key_builder):
    await explain()

    key_builder.assert_called_once()
    arguments = key_builder.call_args.kwargs
    messages = gateway.await_args.args[0]
    assert arguments == {
        "messages": messages,
        "task": "trend_explanation",
        "provider": "cloud",
        "model": PRIMARY_MODEL,
        "prompt_version": "v1",
        "max_completion_tokens": MAX_TOKENS,
        "response_model": TrendExplanation,
    }
    assert gateway.await_args.kwargs["model"] == PRIMARY_MODEL
    assert cache.keys_read() == [build_cache_key(**arguments)]


async def test_completion_token_limit_changes_the_key(explain, gateway, cache, settings):
    await explain()
    settings.llm_max_completion_tokens = MAX_TOKENS + 1
    await explain()

    first, second = cache.keys_read()
    assert first != second
    assert gateway.await_count == 2


async def test_primary_model_changes_the_key(explain, gateway, cache, monkeypatch):
    await explain()
    monkeypatch.setattr(agent, "PRIMARY_MODEL", "another-model")
    await explain()

    first, second = cache.keys_read()
    assert first != second
    assert gateway.await_count == 2


async def test_different_source_inputs_produce_different_keys(
    explain, gateway, cache, gateway_response
):
    await explain()
    await explain(classification=make_classification(query="gaming mouse"))
    await explain(classification=make_classification(data_quality_score=0.8))
    gateway_response["content"] = make_content(with_sentiment=False)
    await explain(sentiment=None)

    assert len(set(cache.keys_read())) == 4
    assert gateway.await_count == 4


async def test_classification_cache_hit_flag_does_not_change_the_key(explain, gateway, cache):
    await explain()
    await explain(classification=make_classification(cache_hit=True))

    first, second = cache.keys_read()
    assert first == second
    gateway.assert_awaited_once()


# --- Stored entry -------------------------------------------------------------


async def test_entry_preserves_usage_and_metadata(explain, gateway, cache):
    await explain()

    entry = cache.set_calls[0]["entry"]
    assert isinstance(entry, CachedLLMResponse)
    assert entry.provider == "gateway-provider"
    assert entry.model == "gateway-model"
    assert [getattr(entry, name) for name in TOKEN_FIELDS] == [11, 22, 33]


@pytest.mark.parametrize(
    "usage, tokens",
    [
        pytest.param(None, [0, 0, 0], id="none"),
        pytest.param({}, [0, 0, 0], id="empty"),
        pytest.param({"prompt_tokens": 11}, [11, 0, 0], id="partial"),
        pytest.param(dict.fromkeys(TOKEN_FIELDS), [0, 0, 0], id="null-values"),
        pytest.param("absent", [0, 0, 0], id="no-usage-key"),
    ],
)
async def test_missing_usage_defaults_to_zero(
    explain, gateway, cache, gateway_response, usage, tokens
):
    if usage == "absent":
        del gateway_response["usage"]
    else:
        gateway_response["usage"] = usage

    await explain()

    entry = cache.set_calls[0]["entry"]
    assert [getattr(entry, name) for name in TOKEN_FIELDS] == tokens


async def test_missing_metadata_falls_back_to_the_request(
    explain, gateway, cache, gateway_response
):
    del gateway_response["provider"]
    del gateway_response["model"]

    await explain()

    entry = cache.set_calls[0]["entry"]
    assert entry.provider == "cloud"
    assert entry.model == PRIMARY_MODEL


async def test_ollama_fallback_response_is_returned_but_not_cached(
    explain, gateway, cache, gateway_response
):
    gateway_response["provider"] = "ollama"

    result = await explain()

    assert result == expected(gateway_response["content"])
    gateway.assert_awaited_once()
    assert cache.operations == ["get"]
    assert cache.set_calls == []
    assert cache.store == {}


# --- Validation safety --------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("not json", id="not-json"),
        pytest.param("{}", id="missing-fields"),
        pytest.param(make_content(risk_level="high"), id="inconsistent"),
    ],
)
async def test_invalid_gateway_response_is_not_cached(
    explain, gateway, cache, gateway_response, content
):
    gateway_response["content"] = content

    with pytest.raises(ValueError):
        await explain()

    assert cache.operations == ["get"]
    assert cache.store == {}


async def test_gateway_error_propagates_unchanged(explain, gateway, cache):
    error = RuntimeError("gateway unavailable")
    gateway.side_effect = error

    with pytest.raises(RuntimeError) as raised:
        await explain()

    assert raised.value is error
    assert cache.operations == ["get"]


@pytest.mark.parametrize(
    "overrides, message",
    [
        pytest.param({"classification": {}}, "must be a TrendClassification", id="type"),
        pytest.param(
            {"classification": make_classification(momentum="rocketing")},
            "unknown momentum",
            id="label",
        ),
        pytest.param({"sentiment": {}}, "exactly the expected keys", id="sentiment"),
    ],
)
async def test_invalid_input_is_rejected_before_cache_or_gateway(
    explain, gateway, cache, overrides, message
):
    error = TypeError if "must be a" in message else ValueError

    with pytest.raises(error, match=message):
        await explain(**overrides)

    gateway.assert_not_awaited()
    assert cache.calls == []


# --- Numeric robustness -------------------------------------------------------


UNUSABLE_NUMBERS = [
    pytest.param(10**400, id="huge-int"),
    pytest.param(-(10**400), id="huge-negative-int"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="inf"),
    pytest.param(float("-inf"), id="negative-inf"),
]


@pytest.mark.parametrize("value", UNUSABLE_NUMBERS)
async def test_check_number_rejects_unusable_value(value):
    with pytest.raises(ValueError, match="must be a finite number"):
        agent._check_number(value, "field")


@pytest.mark.parametrize("value", [True, False, "1", None])
async def test_check_number_rejects_unsupported_type(value):
    with pytest.raises(TypeError, match="must be a finite number"):
        agent._check_number(value, "field")


@pytest.mark.parametrize("value", [0, -5, 10**300, 0.0, -2.5, 1e308])
async def test_check_number_accepts_finite_value(value):
    agent._check_number(value, "field")


@pytest.mark.parametrize("value", UNUSABLE_NUMBERS)
async def test_unusable_number_is_rejected_before_cache_or_gateway(explain, gateway, cache, value):
    with pytest.raises(ValueError):
        await explain(classification=make_classification(data_quality_score=value))

    gateway.assert_not_awaited()
    assert cache.calls == []
