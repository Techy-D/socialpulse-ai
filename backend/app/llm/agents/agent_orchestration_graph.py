"""Run the diagnosis, trend and content agents conditionally, in parallel.

Separate from ``content_graph``: nothing here is persisted, published or sent
for approval. Nothing here logs inputs, outputs or workspace identifiers.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Generic, Literal, Self, TypedDict, TypeVar
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    InstanceOf,
    SkipValidation,
    ValidationError,
    computed_field,
    model_validator,
)

from app.llm.agents.content_generation_agent import generate_content_drafts
from app.llm.agents.diagnosis_agent import generate_diagnosis_explanation
from app.llm.agents.trend_explanation_agent import generate_trend_explanation
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
)
from app.llm.schemas.diagnosis_explanation import DiagnosisExplanation
from app.llm.schemas.trend_explanation import TrendExplanation
from app.nlp.trend_models import TrendClassification
from app.services.llm_response_cache import LLMResponseCache

Capability = Literal["diagnosis", "trend", "content"]
Provider = Literal["cloud", "ollama"]
BranchStatus = Literal["succeeded", "failed", "skipped"]
ResultT = TypeVar("ResultT")
_USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")

# Validation errors must not echo user data back to whoever logs them.
_PRIVATE = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class TrendInput(BaseModel):
    model_config = _PRIVATE

    classification: InstanceOf[TrendClassification] = Field(repr=False)
    # The trend agent's TrendSentimentResult. It validates the contents.
    sentiment: Mapping[str, Any] | None = Field(default=None, repr=False)


class OrchestrationRequest(BaseModel):
    """At least one of ``diagnosis``, ``trend`` or ``content`` is required."""

    # Arbitrary types are needed to annotate the cache interface.
    model_config = ConfigDict(**_PRIVATE, arbitrary_types_allowed=True)

    diagnosis: dict[str, Any] | None = Field(default=None, repr=False, exclude=True)
    trend: TrendInput | None = Field(default=None, repr=False, exclude=True)
    content: ContentGenerationRequest | None = Field(default=None, repr=False, exclude=True)
    provider: Provider = "cloud"
    # Passed to every agent for response caching.
    workspace_id: UUID | None = Field(default=None, repr=False, exclude=True)
    # An interface, so no runtime isinstance check.
    cache: SkipValidation[LLMResponseCache | None] = Field(default=None, repr=False, exclude=True)

    @property
    def requested(self) -> tuple[Capability, ...]:
        inputs: tuple[tuple[Capability, object], ...] = (
            ("diagnosis", self.diagnosis),
            ("trend", self.trend),
            ("content", self.content),
        )
        return tuple(name for name, value in inputs if value is not None)

    @model_validator(mode="after")
    def _require_a_capability(self) -> Self:
        if not self.requested:
            raise ValueError("select at least one of: diagnosis, trend, content")
        return self


class ContentGenerationResult(BaseModel):
    """Validated drafts plus the gateway metadata for that call."""

    model_config = _PRIVATE

    drafts: ContentDrafts = Field(repr=False)
    provider: str
    model: str
    usage: dict[str, int]
    # True when a cloud request was answered by the local model.
    fallback_used: bool


class CapabilityOutcome(BaseModel, Generic[ResultT]):
    model_config = _PRIVATE

    status: BranchStatus = "skipped"
    result: ResultT | None = Field(default=None, repr=False)
    # Exception class name only. Messages can carry user data or model output.
    error_type: str | None = None

    @model_validator(mode="after")
    def _status_matches_fields(self) -> Self:
        if (self.status == "succeeded") != (self.result is not None):
            raise ValueError("only a succeeded outcome has a result")
        if (self.status == "failed") != (self.error_type is not None):
            raise ValueError("only a failed outcome has an error_type")
        return self


class OrchestrationResult(BaseModel):
    model_config = _PRIVATE

    requested_provider: Provider
    requested: tuple[Capability, ...]
    diagnosis: CapabilityOutcome[DiagnosisExplanation]
    trend: CapabilityOutcome[TrendExplanation]
    content: CapabilityOutcome[ContentGenerationResult]

    @computed_field
    @property
    def succeeded(self) -> tuple[Capability, ...]:
        return self._with_status("succeeded")

    @computed_field
    @property
    def failed(self) -> tuple[Capability, ...]:
        return self._with_status("failed")

    @computed_field
    @property
    def status(self) -> Literal["succeeded", "partial", "failed"]:
        if not self.failed:
            return "succeeded"
        return "partial" if self.succeeded else "failed"

    def _with_status(self, status: BranchStatus) -> tuple[Capability, ...]:
        return tuple(n for n in self.requested if getattr(self, n).status == status)


class _State(TypedDict, total=False):
    request: OrchestrationRequest
    cancelled: asyncio.Event
    diagnosis: CapabilityOutcome[DiagnosisExplanation]
    trend: CapabilityOutcome[TrendExplanation]
    content: CapabilityOutcome[ContentGenerationResult]


async def _run_diagnosis(request: OrchestrationRequest) -> DiagnosisExplanation:
    return await generate_diagnosis_explanation(
        request.diagnosis,
        provider=request.provider,
        workspace_id=request.workspace_id,
        cache=request.cache,
    )


async def _run_trend(request: OrchestrationRequest) -> TrendExplanation:
    return await generate_trend_explanation(
        request.trend.classification,
        request.trend.sentiment,
        provider=request.provider,
        workspace_id=request.workspace_id,
        cache=request.cache,
    )


def _parse_content_response(
    response: object, requested_provider: Provider
) -> ContentGenerationResult:
    """Check the gateway envelope and drafts.

    Raises ``ValueError`` with a fixed message that never includes a value
    from the response.
    """
    if not isinstance(response, Mapping):
        raise ValueError("content gateway response must be a mapping")

    text = {name: response.get(name) for name in ("content", "provider", "model")}
    for name, value in text.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"content gateway '{name}' must be a non-empty string")

    # "cloud" is a routing choice; cloud replies name the upstream provider,
    # or "unknown" when the gateway cannot tell.
    if text["provider"] not in ("gemini", "groq", "openrouter", "unknown", "ollama"):
        raise ValueError("content gateway 'provider' is not supported")

    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("content gateway 'usage' must be a mapping")

    counts = {name: usage.get(name) for name in _USAGE_FIELDS}
    for name, count in counts.items():
        # bool is a subclass of int, so it has to be rejected explicitly.
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"content gateway '{name}' must be a non-negative integer")

    try:
        drafts = ContentDrafts.model_validate_json(text["content"])
    except ValidationError:
        # The original message quotes the model output.
        raise ValueError("content gateway drafts are invalid") from None

    return ContentGenerationResult(
        drafts=drafts,
        provider=text["provider"],
        model=text["model"],
        usage=counts,
        fallback_used=(requested_provider == "cloud" and text["provider"] == "ollama"),
    )


async def _run_content(request: OrchestrationRequest) -> ContentGenerationResult:
    response = await generate_content_drafts(
        request.content,
        provider=request.provider,
        workspace_id=request.workspace_id,
        cache=request.cache,
    )
    return _parse_content_response(response, request.provider)


def _branch(
    capability: Capability,
    run: Callable[[OrchestrationRequest], Awaitable[Any]],
    outcome_type: type[CapabilityOutcome],
) -> Callable[[_State], Awaitable[dict[str, Any]]]:
    """Build a node that records its own failure, so siblings keep running."""

    async def node(state: _State) -> dict[str, Any]:
        try:
            result = await run(state["request"])
            outcome = outcome_type(status="succeeded", result=result)
        except asyncio.CancelledError:
            state["cancelled"].set()
            raise
        except Exception as exc:  # noqa: BLE001 - reported in the outcome
            outcome = outcome_type(status="failed", error_type=type(exc).__name__)

        return {capability: outcome}

    return node


def _validate(state: _State) -> dict[str, Any]:
    # Guards against requests built without validation (model_construct).
    if not state["request"].requested:
        raise ValueError("select at least one of: diagnosis, trend, content")
    return {}


def _select(state: _State) -> list[str]:
    return [f"run_{name}" for name in state["request"].requested]


def _build_graph():
    graph = StateGraph(_State)
    graph.add_node("validate", _validate)

    branches = (
        ("diagnosis", _run_diagnosis, CapabilityOutcome[DiagnosisExplanation]),
        ("trend", _run_trend, CapabilityOutcome[TrendExplanation]),
        ("content", _run_content, CapabilityOutcome[ContentGenerationResult]),
    )
    for capability, run, outcome_type in branches:
        graph.add_node(f"run_{capability}", _branch(capability, run, outcome_type))
        graph.add_edge(f"run_{capability}", END)

    graph.add_edge(START, "validate")
    graph.add_conditional_edges("validate", _select, [f"run_{name}" for name, _, _ in branches])

    # False also stops a parent graph's checkpointer from being inherited.
    return graph.compile(checkpointer=False)


_GRAPH = _build_graph()


async def run_agent_orchestration(
    request: OrchestrationRequest,
) -> OrchestrationResult:
    """Run the requested agents and report each outcome.

    Agent errors are returned as failed outcomes. Invalid requests raise
    ``ValueError`` and cancellation raises ``asyncio.CancelledError``.
    """
    if not isinstance(request, OrchestrationRequest):
        raise ValueError("request must be an OrchestrationRequest")

    cancelled = asyncio.Event()

    try:
        # LangSmith, if configured, would otherwise upload the graph state.
        with tracing_context(enabled=False):
            state = await _GRAPH.ainvoke({"request": request, "cancelled": cancelled})
    except BaseException:
        # Some LangGraph versions replace a node's CancelledError.
        if cancelled.is_set():
            raise asyncio.CancelledError() from None
        raise

    # Others drop the cancelled node and return normally.
    if cancelled.is_set():
        raise asyncio.CancelledError()

    return OrchestrationResult(
        requested_provider=request.provider,
        requested=request.requested,
        **{name: state[name] for name in request.requested},
        **{
            name: {"status": "skipped"}
            for name in ("diagnosis", "trend", "content")
            if name not in request.requested
        },
    )
