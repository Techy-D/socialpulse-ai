"""Tests for app.agents.agent_orchestration_graph. No LLM or network calls."""

import asyncio
import contextvars
import logging
import os
from enum import Enum
from itertools import combinations, permutations
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from langsmith import tracing_context
from langsmith.run_helpers import get_tracing_context
from pydantic import ValidationError

from app.llm.agents import agent_orchestration_graph as orch
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
)
from app.llm.schemas.diagnosis_explanation import DiagnosisExplanation
from app.llm.schemas.trend_explanation import TrendExplanation
from app.nlp.trend_models import TrendClassification

CAPABILITIES = ("diagnosis", "trend", "content")
COMBINATIONS = [combo for size in (1, 2, 3) for combo in combinations(CAPABILITIES, size)]
AGENT_NAMES = {
    "diagnosis": "generate_diagnosis_explanation",
    "trend": "generate_trend_explanation",
    "content": "generate_content_drafts",
}
SECRET = "SECRET-sensitive-value-9f3a"
GUARD_SECONDS = 5  # Deadlock guard only; no assertion depends on elapsed time.


# --- Schema fixtures -------------------------------------------------------
# The orchestrator only passes these objects through, so they are built without
# field validation. Swap in real constructors here if the schemas require it.


def make_classification():
    if issubclass(TrendClassification, Enum):
        return next(iter(TrendClassification))
    if hasattr(TrendClassification, "model_construct"):
        return TrendClassification.model_construct()
    # Blank instance of the real class: passes isinstance, has no field values.
    return object.__new__(TrendClassification)


def make_request(combo=CAPABILITIES, **overrides):
    values = {}
    if "diagnosis" in combo:
        values["diagnosis"] = {"issue": "example"}
    if "trend" in combo:
        values["trend"] = orch.TrendInput(classification=make_classification())
    if "content" in combo:
        values["content"] = ContentGenerationRequest.model_construct()
    values.update(overrides)
    return orch.OrchestrationRequest(**values)


def make_sensitive_inputs():
    """Plant SECRET in all three inputs.

    model_construct can drop unknown names, so only declared content fields
    are used, and their presence is checked to avoid a vacuous test.
    """
    fields = ContentGenerationRequest.model_fields
    assert fields, "ContentGenerationRequest declares no fields"
    return {
        "diagnosis": {"note": SECRET},
        "trend": orch.TrendInput(classification=make_classification(), sentiment={"note": SECRET}),
        "content": ContentGenerationRequest.model_construct(**dict.fromkeys(fields, SECRET)),
    }


def envelope(**overrides):
    response = {
        "content": "{}",
        "provider": "gemini",
        "model": "test-model",
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }
    response.update(overrides)
    return response


@pytest.fixture
def drafts(monkeypatch):
    """Accept any draft JSON, independent of the ContentDrafts fields."""
    instance = ContentDrafts.model_construct()
    monkeypatch.setattr(ContentDrafts, "model_validate_json", MagicMock(return_value=instance))
    return instance


@pytest.fixture
def agents(monkeypatch, drafts):
    """Replace all three agents in the orchestrator's namespace."""
    mocks = {
        "diagnosis": AsyncMock(return_value=DiagnosisExplanation.model_construct()),
        "trend": AsyncMock(return_value=TrendExplanation.model_construct()),
        "content": AsyncMock(return_value=envelope()),
    }
    for capability, mock in mocks.items():
        monkeypatch.setattr(orch, AGENT_NAMES[capability], mock)
    return mocks


async def settle(task):
    """Wait for a task without letting a timeout look like a cancellation."""
    done, _ = await asyncio.wait({task}, timeout=GUARD_SECONDS)
    if not done:
        task.cancel()
        pytest.fail("orchestration did not finish")


async def wait_all(events):
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in events)), GUARD_SECONDS)


# --- 1. Request validation -------------------------------------------------


@pytest.mark.parametrize("combo", COMBINATIONS)
def test_valid_capability_combinations(combo):
    assert make_request(combo).requested == combo


def test_empty_request_is_rejected():
    with pytest.raises(ValidationError):
        orch.OrchestrationRequest()


@pytest.mark.parametrize("provider", ["openai", "gemini", "", None])
def test_invalid_provider_is_rejected(provider):
    with pytest.raises(ValidationError):
        make_request(("diagnosis",), provider=provider)


@pytest.mark.parametrize("value", [None, "rising", {}, 1, object()])
def test_invalid_trend_classification_is_rejected(value):
    with pytest.raises(ValidationError):
        orch.TrendInput(classification=value)


def test_validation_error_does_not_echo_input():
    with pytest.raises(ValidationError) as info:
        make_request(("diagnosis",), provider=SECRET)

    leaked = SECRET in str(info.value)
    assert not leaked, "validation error exposed its input"


def test_workspace_and_cache_are_not_serialized_or_shown():
    workspace_id = uuid4()
    cache = MagicMock()
    cache.__repr__ = MagicMock(return_value=SECRET)
    request = make_request(("diagnosis",), workspace_id=workspace_id, cache=cache)

    dumped = request.model_dump()
    assert "workspace_id" not in dumped
    assert "cache" not in dumped

    for text in (request.model_dump_json(), repr(request), str(request)):
        leaked = str(workspace_id) in text or SECRET in text
        assert not leaked, "workspace ID or cache was exposed"


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
@pytest.mark.parametrize("field", CAPABILITIES)
@pytest.mark.parametrize(
    "serialize",
    [
        lambda request: repr(request.model_dump()),
        lambda request: request.model_dump_json(),
        repr,
    ],
    ids=["model_dump", "model_dump_json", "repr"],
)
def test_sensitive_inputs_are_not_exposed(field, serialize):
    request = orch.OrchestrationRequest(**{field: make_sensitive_inputs()[field]})

    leaked = SECRET in serialize(request)

    assert not leaked, f"sensitive {field} input was exposed"


@pytest.mark.asyncio
async def test_agents_receive_original_sensitive_inputs(agents):
    inputs = make_sensitive_inputs()
    request = orch.OrchestrationRequest(**inputs)

    result = await orch.run_agent_orchestration(request)

    assert result.succeeded == CAPABILITIES
    diagnosis_call = agents["diagnosis"].await_args
    trend_call = agents["trend"].await_args
    content_call = agents["content"].await_args
    received = (
        diagnosis_call.args[0] == {"note": SECRET}
        and trend_call.args[0] is inputs["trend"].classification
        and trend_call.args[1] == {"note": SECRET}
        and content_call.args[0] is inputs["content"]
        and all(
            getattr(content_call.args[0], name) == SECRET
            for name in ContentGenerationRequest.model_fields
        )
    )
    assert received, "an agent did not receive its original input"


@pytest.mark.asyncio
async def test_unvalidated_empty_request_is_rejected(agents):
    with pytest.raises(ValueError):
        await orch.run_agent_orchestration(orch.OrchestrationRequest.model_construct())

    for mock in agents.values():
        mock.assert_not_called()


@pytest.mark.asyncio
async def test_non_request_object_is_rejected(agents):
    with pytest.raises(TypeError):
        await orch.run_agent_orchestration({"diagnosis": {}})

    for mock in agents.values():
        mock.assert_not_called()


# --- 2. Conditional execution ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("combo", COMBINATIONS)
async def test_only_requested_agents_run(agents, combo):
    result = await orch.run_agent_orchestration(make_request(combo))

    assert result.requested == combo
    assert result.succeeded == combo
    assert result.failed == ()
    assert result.status == "succeeded"
    for capability in CAPABILITIES:
        outcome = getattr(result, capability)
        if capability in combo:
            agents[capability].assert_awaited_once()
            assert outcome.status == "succeeded"
        else:
            agents[capability].assert_not_called()
            assert outcome.status == "skipped"
            assert outcome.result is None
            assert outcome.error_type is None


# --- 3. Parallel execution -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("combo", [c for c in COMBINATIONS if len(c) > 1])
async def test_requested_agents_run_concurrently(agents, combo):
    started = {name: asyncio.Event() for name in combo}

    def barrier(name, value):
        async def run(*args, **kwargs):
            started[name].set()
            # Sequential execution would deadlock here.
            await asyncio.gather(*(event.wait() for event in started.values()))
            return value

        return run

    for name in combo:
        agents[name].side_effect = barrier(name, agents[name].return_value)

    result = await asyncio.wait_for(
        orch.run_agent_orchestration(make_request(combo)), GUARD_SECONDS
    )

    assert result.succeeded == combo


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", CAPABILITIES)
async def test_slow_branch_blocks_neither_siblings_nor_completion(agents, slow):
    release = asyncio.Event()
    slow_started = asyncio.Event()
    finished = {name: asyncio.Event() for name in CAPABILITIES if name != slow}

    def held(value):
        async def run(*args, **kwargs):
            slow_started.set()
            await release.wait()
            return value

        return run

    def quick(name, value):
        async def run(*args, **kwargs):
            finished[name].set()
            return value

        return run

    for name in CAPABILITIES:
        value = agents[name].return_value
        agents[name].side_effect = held(value) if name == slow else quick(name, value)

    task = asyncio.create_task(orch.run_agent_orchestration(make_request()))
    try:
        await wait_all([slow_started, *finished.values()])
        for _ in range(10):  # Let the graph process the finished branches.
            await asyncio.sleep(0)
        assert not task.done()

        release.set()
        await settle(task)
        assert task.result().succeeded == CAPABILITIES
    finally:
        task.cancel()


# --- 4. Successful execution -----------------------------------------------


@pytest.mark.asyncio
async def test_results_and_agent_arguments_are_mapped(agents, drafts):
    request = make_request()

    result = await orch.run_agent_orchestration(request)

    assert result.diagnosis.result is agents["diagnosis"].return_value
    assert result.trend.result is agents["trend"].return_value
    assert result.content.result.drafts is drafts
    agents["diagnosis"].assert_awaited_once_with(
        request.diagnosis, provider="cloud", workspace_id=None, cache=None
    )
    agents["content"].assert_awaited_once_with(
        request.content, provider="cloud", workspace_id=None, cache=None
    )
    ContentDrafts.model_validate_json.assert_called_once_with("{}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "actual", "fallback"),
    [
        ("cloud", "gemini", False),
        ("cloud", "groq", False),
        ("cloud", "openrouter", False),
        ("cloud", "unknown", False),
        ("cloud", "ollama", True),
        ("ollama", "ollama", False),
    ],
)
async def test_content_metadata_and_provider(agents, requested, actual, fallback):
    usage = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
    agents["content"].return_value = envelope(
        provider=actual, model="model-x", usage={**usage, "extra": 99}
    )

    result = await orch.run_agent_orchestration(make_request(("content",), provider=requested))

    content = result.content.result
    assert result.requested_provider == requested
    assert content.provider == actual
    assert content.model == "model-x"
    assert content.usage == usage
    assert content.fallback_used is fallback
    agents["content"].assert_awaited_once()
    assert agents["content"].await_args.kwargs == {
        "provider": requested,
        "workspace_id": None,
        "cache": None,
    }


# --- 5. Failure isolation --------------------------------------------------


class PrivateFailure(RuntimeError):
    pass


FAILURE_CASES = [
    (combo, failing)
    for combo in COMBINATIONS
    for size in range(1, len(combo) + 1)
    for failing in combinations(combo, size)
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("combo", "failing"), FAILURE_CASES)
async def test_failures_are_isolated_and_sanitized(agents, combo, failing):
    for name in failing:
        agents[name].side_effect = PrivateFailure(SECRET)

    result = await orch.run_agent_orchestration(make_request(combo))

    succeeded = tuple(name for name in combo if name not in failing)
    expected = "failed" if not succeeded else "partial"
    assert result.status == expected
    assert result.failed == failing
    assert result.succeeded == succeeded
    for name in combo:
        agents[name].assert_awaited_once()
        outcome = getattr(result, name)
        if name in failing:
            assert outcome.status == "failed"
            assert outcome.error_type == "PrivateFailure"
            assert outcome.result is None
        else:
            assert outcome.status == "succeeded"
            assert outcome.error_type is None

    dumped = result.model_dump_json(exclude={name: {"result"} for name in CAPABILITIES})
    for text in (dumped, repr(result)):
        leaked = SECRET in text
        assert not leaked, "exception message was exposed"


@pytest.mark.asyncio
async def test_invalid_content_response_fails_only_content(agents):
    agents["content"].return_value = envelope(provider=SECRET)

    result = await orch.run_agent_orchestration(make_request())

    assert result.status == "partial"
    assert result.failed == ("content",)
    assert result.content.error_type == "ValueError"
    leaked = SECRET in repr(result)
    assert not leaked, "response value was exposed"


# --- 6. Cache and workspace ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_workspace", "has_cache"),
    [(True, True), (True, False), (False, True), (False, False)],
)
@pytest.mark.parametrize("sentiment", [None, {"label": "neutral"}])
async def test_all_agents_receive_workspace_and_cache(agents, has_workspace, has_cache, sentiment):
    workspace_id = uuid4() if has_workspace else None
    cache = object() if has_cache else None
    classification = make_classification()
    request = make_request(
        trend=orch.TrendInput(classification=classification, sentiment=sentiment),
        workspace_id=workspace_id,
        cache=cache,
        provider="ollama",
    )

    await orch.run_agent_orchestration(request)

    for name in CAPABILITIES:
        agents[name].assert_awaited_once()
        kwargs = agents[name].await_args.kwargs
        assert set(kwargs) == {"provider", "workspace_id", "cache"}
        assert kwargs["provider"] == "ollama"
        assert kwargs["workspace_id"] == workspace_id
        assert kwargs["cache"] is cache

    assert agents["diagnosis"].await_args.args == (request.diagnosis,)
    assert agents["trend"].await_args.args[0] is classification
    assert agents["trend"].await_args.args[1] == sentiment
    assert agents["content"].await_args.args == (request.content,)


# --- 7. Content response parsing -------------------------------------------


def assert_rejected(response, message, error=ValueError):
    with pytest.raises(error) as info:
        orch._parse_content_response(response, "cloud")

    matches = str(info.value) == message
    assert matches, "unexpected parser error message"
    return info.value


@pytest.mark.parametrize("response", [None, "text", 1, [], ()])
def test_non_mapping_response(response):
    assert_rejected(response, "content gateway response must be a mapping", TypeError)


@pytest.mark.parametrize("field", ["content", "provider", "model"])
@pytest.mark.parametrize("value", [None, "", "   ", 123])
def test_invalid_text_field(field, value):
    assert_rejected(
        envelope(**{field: value}),
        f"content gateway '{field}' must be a non-empty string",
    )


@pytest.mark.parametrize("field", ["content", "provider", "model"])
def test_missing_text_field(field):
    response = envelope()
    del response[field]

    assert_rejected(response, f"content gateway '{field}' must be a non-empty string")


@pytest.mark.parametrize("provider", ["cloud", "openai", "Gemini", SECRET])
def test_unsupported_provider(provider):
    assert_rejected(envelope(provider=provider), "content gateway 'provider' is not supported")


@pytest.mark.parametrize("provider", ["gemini", "groq", "openrouter", "unknown", "ollama"])
def test_supported_provider(drafts, provider):
    parsed = orch._parse_content_response(envelope(provider=provider), "cloud")

    assert parsed.provider == provider
    assert parsed.fallback_used is (provider == "ollama")


@pytest.mark.parametrize("usage", [None, [], "usage", 3])
def test_usage_must_be_a_mapping(usage):
    assert_rejected(envelope(usage=usage), "content gateway 'usage' must be a mapping", TypeError)


def test_missing_usage():
    response = envelope()
    del response["usage"]

    assert_rejected(response, "content gateway 'usage' must be a mapping", TypeError)


TOKEN_FIELDS = ["prompt_tokens", "completion_tokens", "total_tokens"]


@pytest.mark.parametrize("field", TOKEN_FIELDS)
def test_missing_token_count(field):
    response = envelope()
    del response["usage"][field]

    assert_rejected(response, f"content gateway '{field}' must be a non-negative integer")


@pytest.mark.parametrize("field", TOKEN_FIELDS)
@pytest.mark.parametrize("value", [None, -1, True, False, 1.5, "1"])
def test_invalid_token_count(field, value):
    response = envelope()
    response["usage"][field] = value

    assert_rejected(response, f"content gateway '{field}' must be a non-negative integer")


@pytest.mark.parametrize("count", [0, 1, 1_000_000])
def test_valid_token_counts(drafts, count):
    usage = dict.fromkeys(TOKEN_FIELDS, count)

    parsed = orch._parse_content_response(envelope(usage=usage), "cloud")

    assert parsed.usage == usage
    assert parsed.drafts is drafts


@pytest.mark.parametrize(
    "content",
    [
        f"{{not json {SECRET}",  # malformed
        f'["{SECRET}"]',  # valid JSON, wrong shape
        f'"{SECRET}"',
        "42",
        "null",
    ],
)
def test_invalid_drafts_do_not_leak_model_output(content):
    error = assert_rejected(envelope(content=content), "content gateway drafts are invalid")

    assert error.__cause__ is None
    assert error.__suppress_context__ is True


def test_local_request_answered_locally_is_not_a_fallback(drafts):
    parsed = orch._parse_content_response(envelope(provider="ollama"), "ollama")

    assert parsed.fallback_used is False


# --- 8. Cancellation -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelling", CAPABILITIES)
async def test_single_branch_cancellation_propagates(agents, cancelling):
    agents[cancelling].side_effect = asyncio.CancelledError()

    task = asyncio.create_task(orch.run_agent_orchestration(make_request((cancelling,))))
    await settle(task)

    assert task.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelling", CAPABILITIES)
@pytest.mark.parametrize("sibling_fails", [False, True])
async def test_cancellation_with_running_siblings(agents, cancelling, sibling_fails):
    started = {name: asyncio.Event() for name in CAPABILITIES}
    release = asyncio.Event()

    def branch(name, value):
        async def run(*args, **kwargs):
            started[name].set()
            await wait_all(started.values())
            if name == cancelling:
                release.set()
                raise asyncio.CancelledError
            # LangGraph may let siblings finish or may cancel them.
            await release.wait()
            if sibling_fails:
                raise PrivateFailure(SECRET)
            return value

        return run

    for name in CAPABILITIES:
        agents[name].side_effect = branch(name, agents[name].return_value)

    task = asyncio.create_task(orch.run_agent_orchestration(make_request()))
    await settle(task)

    assert task.cancelled()


@pytest.mark.asyncio
async def test_external_cancellation_reaches_every_branch(agents):
    started = {name: asyncio.Event() for name in CAPABILITIES}
    cancelled = {name: asyncio.Event() for name in CAPABILITIES}

    def blocked(name):
        async def run(*args, **kwargs):
            started[name].set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled[name].set()
                raise

        return run

    for name in CAPABILITIES:
        agents[name].side_effect = blocked(name)

    task = asyncio.create_task(orch.run_agent_orchestration(make_request()))
    try:
        await wait_all(started.values())
        task.cancel()
        await settle(task)

        assert task.cancelled()
        await wait_all(cancelled.values())
    finally:
        task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(("completed", "cancelled"), list(permutations(CAPABILITIES, 2)))
@pytest.mark.parametrize("external", [False, True], ids=["branch", "external"])
async def test_no_result_after_sibling_success_then_cancellation(
    agents, completed, cancelled, external
):
    sibling_done = asyncio.Event()
    branch_waiting = asyncio.Event()
    branch_cancelled = asyncio.Event()
    sibling_tasks = []
    value = agents[completed].return_value

    async def succeed(*args, **kwargs):
        # Signal only once the task running this branch has finished.
        task = asyncio.current_task()
        sibling_tasks.append(task)
        task.add_done_callback(lambda _: sibling_done.set())
        return value

    async def cancel(*args, **kwargs):
        try:
            await sibling_done.wait()
            if not external:
                raise asyncio.CancelledError
            branch_waiting.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            branch_cancelled.set()
            raise

    agents[completed].side_effect = succeed
    agents[cancelled].side_effect = cancel

    task = asyncio.create_task(orch.run_agent_orchestration(make_request((completed, cancelled))))
    try:
        if external:
            await wait_all([sibling_done, branch_waiting])
            task.cancel()
        await settle(task)

        # A cancelled task has no return value, so no result escaped.
        assert task.cancelled()
        with pytest.raises(asyncio.CancelledError):
            task.result()
        assert branch_cancelled.is_set()
        assert len(sibling_tasks) == 1
        assert not sibling_tasks[0].cancelled()
        assert sibling_tasks[0].exception() is None
    finally:
        task.cancel()


# --- 9. Tracing and privacy ------------------------------------------------


@pytest.mark.asyncio
async def test_langsmith_isolation_preserves_caller_context(agents, monkeypatch):
    """LangSmith is off inside agents and restored for the caller afterwards.

    The ContextVar and environment variable only show that unrelated caller
    state is left alone. They do not verify that Langfuse tracing works; that
    needs an integration test against the real gateway.
    """
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    # An arbitrary caller-owned context value, not a Langfuse API.
    caller_context = contextvars.ContextVar("caller_context", default=None)
    seen = []

    def observe(value):
        async def run(*args, **kwargs):
            seen.append(
                (
                    get_tracing_context()["enabled"],
                    caller_context.get(),
                    os.environ.get("LANGFUSE_TRACING_ENABLED"),
                )
            )
            return value

        return run

    for name in CAPABILITIES:
        agents[name].side_effect = observe(agents[name].return_value)

    token = caller_context.set("caller-value")
    try:
        with tracing_context(enabled=True):
            await orch.run_agent_orchestration(make_request())
            assert get_tracing_context()["enabled"] is True
    finally:
        caller_context.reset(token)

    assert seen == [(False, "caller-value", "true")] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_nothing_sensitive_is_logged_or_printed(agents, caplog, capfd, fails):
    caplog.set_level(logging.DEBUG)
    workspace_id = uuid4()
    request = make_request(**make_sensitive_inputs(), workspace_id=workspace_id)
    if fails:
        for mock in agents.values():
            mock.side_effect = PrivateFailure(SECRET)
    else:
        agents["content"].return_value = envelope(content=SECRET)

    await orch.run_agent_orchestration(request)

    output = capfd.readouterr()
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for text in (logged, caplog.text, output.out, output.err):
        leaked = SECRET in text or str(workspace_id) in text
        assert not leaked, "sensitive data was logged or printed"
    assert not [r for r in caplog.records if r.name.startswith(orch.__name__)]
