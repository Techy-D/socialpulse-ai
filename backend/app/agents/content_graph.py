"""Persistent, approval-gated content workflow."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypedDict
from uuid import UUID

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.agents.compliance_checker import check_draft
from app.core.config import settings
from app.llm.agents.content_generation_agent import generate_content_drafts
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
    InstagramDraft,
    LinkedInDraft,
    YouTubeDraft,
)
from app.nlp.topic_embeddings import EmbeddingProvider

_PLATFORM_MODELS = {
    "instagram": InstagramDraft,
    "youtube": YouTubeDraft,
    "linkedin": LinkedInDraft,
}


class ContentGraphState(TypedDict, total=False):
    workspace_id: str
    draft_id: str
    content_revision: int
    content_fingerprint: str
    request: dict[str, Any]
    provider: str
    platform: str
    seed_drafts: dict[str, Any]
    drafts: dict[str, Any]
    adapted: dict[str, Any]
    checks: dict[str, Any]
    review: dict[str, Any]
    outcome: str
    comparison_drafts: list[dict[str, Any]]


class ComplianceCheckpointError(RuntimeError):
    """A present graph checkpoint does not contain trustworthy compliance state."""


def thread_id_for_draft(draft_id: UUID | str, content_revision: int = 1) -> str:
    """Derive an isolated checkpoint thread for one persisted content revision.

    Revision 1 retains the Day 6 thread ID for backward compatibility.
    """
    if type(content_revision) is not int or content_revision < 1:
        raise ValueError("content_revision must be a positive integer")
    prefix = f"content-draft:{UUID(str(draft_id))}"
    return prefix if content_revision == 1 else f"{prefix}:revision:{content_revision}"


def _content_fingerprint(content: dict[str, Any]) -> str:
    serialized = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _validate(state: ContentGraphState) -> dict[str, Any]:
    request = ContentGenerationRequest.model_validate(state.get("request"))
    workspace_id = str(UUID(state["workspace_id"]))
    draft_id = str(UUID(state["draft_id"]))
    result = {
        "request": request.model_dump(mode="json"),
        "workspace_id": workspace_id,
        "draft_id": draft_id,
    }
    platform = state.get("platform")
    if platform is not None:
        if platform not in {"instagram", "youtube", "linkedin"}:
            raise ValueError("Unsupported draft platform.")
        result["platform"] = platform
    if "seed_drafts" in state:
        seed_drafts = state["seed_drafts"]
        platform = state.get("platform")
        if platform:
            if set(seed_drafts) != {platform}:
                raise ValueError("Seed content must match the persisted draft platform.")
            result["seed_drafts"] = {
                platform: _PLATFORM_MODELS[platform]
                .model_validate(seed_drafts[platform])
                .model_dump(mode="json")
            }
        else:
            result["seed_drafts"] = ContentDrafts.model_validate(
                seed_drafts
            ).model_dump(mode="json")
    return result


async def _generate(state: ContentGraphState) -> dict[str, Any]:
    if "seed_drafts" in state:
        return {"drafts": state["seed_drafts"]}
    request = ContentGenerationRequest.model_validate(state["request"])
    response = await generate_content_drafts(request, provider=state.get("provider", "cloud"))
    drafts = ContentDrafts.model_validate_json(response["content"])
    return {"drafts": drafts.model_dump(mode="json")}


def _adapt(state: ContentGraphState) -> dict[str, Any]:
    """Validate and normalize platform-specific output from the generation agent."""
    platform = state.get("platform")
    if platform:
        content = _PLATFORM_MODELS[platform].model_validate(
            state["drafts"][platform]
        )
        return {"adapted": {platform: content.model_dump(mode="json")}}
    return {"adapted": ContentDrafts.model_validate(state["drafts"]).model_dump(mode="json")}


async def _check(state: ContentGraphState, comparison_drafts=(), embedding_provider=None) -> dict[str, Any]:
    request = ContentGenerationRequest.model_validate(state["request"])
    platform = state.get("platform")
    if platform:
        draft = _PLATFORM_MODELS[platform].model_validate(state["adapted"][platform])
        items = [(platform, draft.model_dump(mode="json"))]
    else:
        drafts = ContentDrafts.model_validate(state["adapted"])
        items = [(name, getattr(drafts, name).model_dump(mode="json")) for name in _PLATFORM_MODELS]
    reports = []
    for name, content in items:
        refs = [row for row in comparison_drafts if row.get("platform") == name]
        result = await check_draft(workspace_id=state["workspace_id"], platform=name,
            draft=content, forbidden_claims=request.brand_profile.forbidden_claims,
            comparison_drafts=refs, embedding_provider=embedding_provider)
        reports.extend(result.violations)
    fingerprint = _content_fingerprint(state["adapted"])
    return {"content_fingerprint": fingerprint, "checks": {"passed": not any(v.severity == "blocking" for v in reports),
        "platforms": [name for name, _ in items], "violations": [v.__dict__ if hasattr(v, "__dict__") else {
            "code": v.code, "severity": v.severity, "platform": v.platform, "field": v.field,
            "reason": v.reason, "matched_phrase": v.matched_phrase,
            "compared_draft_id": v.compared_draft_id, "similarity": v.similarity} for v in reports]}}


def _review(state: ContentGraphState) -> dict[str, Any]:
    drafts = state["adapted"]
    platform = state.get("platform")
    review_drafts = {platform: drafts[platform]} if platform else drafts
    decision = interrupt({
        "stage": "human_review",
        "workspace_id": state["workspace_id"],
        "draft_id": state["draft_id"],
        "drafts": review_drafts,
        "checks": state["checks"],
    })
    if not isinstance(decision, dict) or decision.get("decision") not in {"approved", "rejected"}:
        raise ValueError("Review resume requires an approved or rejected decision.")
    return {"review": decision, "outcome": decision["decision"]}


def _route(state: ContentGraphState) -> str:
    return "approved" if state.get("outcome") == "approved" else "rejected"


def _build(checkpointer, comparison_drafts=(), embedding_provider=None):
    graph = StateGraph(ContentGraphState)
    graph.add_node("input_validation", _validate)
    graph.add_node("draft_generation", _generate)
    graph.add_node("platform_adaptation", _adapt)
    async def run_checks(state):
        if not comparison_drafts and embedding_provider is None:
            return await _check(state)
        return await _check(state, comparison_drafts, embedding_provider)

    graph.add_node("content_checks", run_checks)
    graph.add_node("human_review", _review)
    graph.add_node("compliance_blocked", lambda _: {"outcome": "compliance_blocked"})
    graph.add_node("approved", lambda _: {"outcome": "approved"})
    graph.add_node("rejected", lambda _: {"outcome": "rejected"})
    graph.add_edge(START, "input_validation")
    graph.add_edge("input_validation", "draft_generation")
    graph.add_edge("draft_generation", "platform_adaptation")
    graph.add_edge("platform_adaptation", "content_checks")
    graph.add_conditional_edges("content_checks", lambda s: "compliance_blocked" if not s["checks"]["passed"] else "human_review", {"compliance_blocked": "compliance_blocked", "human_review": "human_review"})
    graph.add_conditional_edges("human_review", _route, {"approved": "approved", "rejected": "rejected"})
    graph.add_edge("approved", END)
    graph.add_edge("rejected", END)
    graph.add_edge("compliance_blocked", END)
    return graph.compile(checkpointer=checkpointer)


_THREAD_LOCK_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_SETUP_LOCK = threading.Lock()


@asynccontextmanager
async def _serialize_thread(thread_id: str):
    with _THREAD_LOCK_GUARD:
        lock, users = _THREAD_LOCKS.get(thread_id, (threading.Lock(), 0))
        _THREAD_LOCKS[thread_id] = (lock, users + 1)
    acquired = False
    try:
        while not acquired:
            acquired = lock.acquire(blocking=False)
            if not acquired:
                await asyncio.sleep(0.001)
        yield
    finally:
        if acquired:
            lock.release()
        with _THREAD_LOCK_GUARD:
            current_lock, users = _THREAD_LOCKS[thread_id]
            if users == 1:
                del _THREAD_LOCKS[thread_id]
            else:
                _THREAD_LOCKS[thread_id] = (current_lock, users - 1)


async def _setup_saver(saver: AsyncSqliteSaver) -> None:
    acquired = False
    try:
        while not acquired:
            acquired = _SETUP_LOCK.acquire(blocking=False)
            if not acquired:
                await asyncio.sleep(0.001)
        await saver.setup()
    finally:
        if acquired:
            _SETUP_LOCK.release()


async def _run_with_checkpoint(path: str, thread_id: str, operation, *, comparison_drafts=(), embedding_provider=None):
    checkpoint_path = Path(path).expanduser()
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    async with _serialize_thread(thread_id), AsyncSqliteSaver.from_conn_string(
        str(checkpoint_path)
    ) as saver:
        await _setup_saver(saver)
        return await operation(_build(saver, comparison_drafts, embedding_provider))


async def start_content_graph(
    *, workspace_id: UUID | str, draft_id: UUID | str,
    request: ContentGenerationRequest | dict[str, Any], provider: str = "cloud",
    platform: str | None = None,
    seed_drafts: ContentDrafts | dict[str, Any] | None = None,
    comparison_drafts: list[dict[str, Any]] | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    checkpoint_path: str | None = None,
    content_revision: int = 1,
):
    """Run until the persisted human-review interrupt for this draft."""
    parsed = ContentGenerationRequest.model_validate(request)
    state: ContentGraphState = {
        "workspace_id": str(UUID(str(workspace_id))),
        "draft_id": str(UUID(str(draft_id))),
        "content_revision": content_revision,
        "request": parsed.model_dump(mode="json"),
        "provider": provider,
    }
    if platform is not None:
        state["platform"] = platform
    if seed_drafts is not None:
        if platform:
            state["seed_drafts"] = {
                platform: _PLATFORM_MODELS[platform]
                .model_validate(seed_drafts[platform])
                .model_dump(mode="json")
            }
        else:
            state["seed_drafts"] = ContentDrafts.model_validate(seed_drafts).model_dump(
                mode="json"
            )
    config = {"configurable": {"thread_id": thread_id_for_draft(draft_id, content_revision)}}

    async def start(graph):
        snapshot = await graph.aget_state(config)
        if snapshot.values:
            if snapshot.values.get("workspace_id") != state["workspace_id"]:
                raise ValueError("Checkpoint belongs to a different workspace.")
            if snapshot.values.get("draft_id") != state["draft_id"]:
                raise ValueError("Checkpoint belongs to a different draft.")
            if snapshot.values.get("content_revision", 1) != content_revision:
                raise ValueError("Checkpoint belongs to a different content revision.")
            if "human_review" in snapshot.next or snapshot.values.get("outcome") in {
                "approved",
                "rejected",
            }:
                return snapshot.values
            if snapshot.next:
                return await graph.ainvoke(None, config)
            raise ValueError("Draft checkpoint is not resumable.")
        return await graph.ainvoke(state, config)

    return await _run_with_checkpoint(
        checkpoint_path or settings.langgraph_checkpoint_path,
        thread_id_for_draft(draft_id, content_revision),
        start,
        comparison_drafts=comparison_drafts or [], embedding_provider=embedding_provider,
    )


async def resume_content_graph(
    *, workspace_id: UUID | str, draft_id: UUID | str, decision: str,
    checkpoint_path: str | None = None,
    content_revision: int = 1,
):
    """Resume the draft's own checkpoint after the approval RPC succeeds."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    expected_workspace = str(UUID(str(workspace_id)))
    expected_draft = str(UUID(str(draft_id)))
    config = {"configurable": {"thread_id": thread_id_for_draft(expected_draft, content_revision)}}

    async def resume(graph):
        snapshot = await graph.aget_state(config)
        values = snapshot.values
        if not values:
            return None
        if values.get("workspace_id") != expected_workspace or values.get("draft_id") != expected_draft:
            raise ValueError("No matching draft checkpoint exists for this workspace.")
        if values.get("content_revision", 1) != content_revision:
            raise ValueError("Checkpoint belongs to a different content revision.")
        if not snapshot.next and values.get("outcome") == decision:
            return values
        if not snapshot.next or "human_review" not in snapshot.next:
            raise ValueError("Draft checkpoint is not waiting for human review.")
        return await graph.ainvoke(Command(resume={"decision": decision}), config)

    return await _run_with_checkpoint(
        checkpoint_path or settings.langgraph_checkpoint_path,
        thread_id_for_draft(expected_draft, content_revision),
        resume,
    )


async def get_content_compliance_status(
    *, workspace_id: UUID | str, draft_id: UUID | str, checkpoint_path: str | None = None,
    content_revision: int = 1, persisted_content: dict[str, Any] | str | None = None,
    platform: str | None = None,
) -> dict[str, Any] | None:
    """Read validated compliance state; return None only when no thread exists.

    Present checkpoints with missing or inconsistent check data raise
    ComplianceCheckpointError so approval callers can fail closed.
    """
    expected_workspace = str(UUID(str(workspace_id)))
    expected_draft = str(UUID(str(draft_id)))
    if type(content_revision) is not int or content_revision < 1:
        raise ComplianceCheckpointError("Persisted draft revision is invalid.")
    expected_content = persisted_content
    if isinstance(expected_content, str):
        try:
            expected_content = json.loads(expected_content)
        except ValueError as exc:
            raise ComplianceCheckpointError("Persisted draft content is malformed.") from exc
    if expected_content is not None:
        if not isinstance(expected_content, dict) or platform not in _PLATFORM_MODELS:
            raise ComplianceCheckpointError("Persisted draft content is malformed.")
        try:
            expected_content = {platform: _PLATFORM_MODELS[platform].model_validate(expected_content).model_dump(mode="json")}
        except (TypeError, ValueError) as exc:
            raise ComplianceCheckpointError("Persisted draft content is malformed.") from exc
    path = Path(checkpoint_path or settings.langgraph_checkpoint_path).expanduser()
    if not path.exists():
        if persisted_content is not None:
            raise ComplianceCheckpointError("Current draft revision has no compliance checkpoint.")
        return None
    config = {"configurable": {"thread_id": thread_id_for_draft(expected_draft, content_revision)}}

    async def read(graph):
        snapshot = await graph.aget_state(config)
        values = snapshot.values
        if not values and snapshot.metadata is None and not snapshot.next and snapshot.created_at is None:
            if persisted_content is not None:
                raise ComplianceCheckpointError("Current draft revision has no compliance checkpoint.")
            return None
        if not isinstance(values, dict):
            raise ComplianceCheckpointError("Checkpoint state is malformed.")
        if values.get("workspace_id") != expected_workspace or values.get("draft_id") != expected_draft:
            raise ComplianceCheckpointError("Checkpoint identity does not match the draft.")
        if values.get("content_revision", 1) != content_revision:
            raise ComplianceCheckpointError("Checkpoint revision does not match the persisted draft.")
        adapted = values.get("adapted")
        fingerprint = values.get("content_fingerprint")
        if not isinstance(adapted, dict):
            raise ComplianceCheckpointError("Checkpoint content is missing or malformed.")
        if fingerprint is not None and fingerprint != _content_fingerprint(adapted):
            raise ComplianceCheckpointError("Checkpoint content fingerprint is inconsistent.")
        if content_revision > 1 and fingerprint is None:
            raise ComplianceCheckpointError("Revision checkpoint has no content fingerprint.")
        if expected_content is not None and values.get("adapted") != expected_content:
            raise ComplianceCheckpointError("Checkpoint content does not match the persisted draft.")
        checks = values.get("checks")
        if not isinstance(checks, dict) or type(checks.get("passed")) is not bool:
            raise ComplianceCheckpointError("Checkpoint compliance state is missing or malformed.")
        violations = checks.get("violations")
        if not isinstance(violations, list) or any(not isinstance(item, dict) for item in violations):
            raise ComplianceCheckpointError("Checkpoint compliance findings are malformed.")
        required_fields = {"code", "severity", "platform", "field", "reason"}
        if any(
            not required_fields.issubset(item)
            or item.get("severity") not in {"blocking", "review_required"}
            or any(not isinstance(item.get(key), str) for key in required_fields)
            for item in violations
        ):
            raise ComplianceCheckpointError("Checkpoint compliance findings are malformed.")
        blocking = any(item.get("severity") == "blocking" for item in violations)
        if checks["passed"] == blocking:
            raise ComplianceCheckpointError("Checkpoint compliance status conflicts with its findings.")
        return checks

    return await _run_with_checkpoint(str(path), thread_id_for_draft(expected_draft, content_revision), read)
