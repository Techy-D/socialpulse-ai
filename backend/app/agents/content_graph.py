"""Persistent, approval-gated content workflow."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypedDict
from uuid import UUID

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.core.config import settings
from app.llm.agents.content_generation_agent import generate_content_drafts
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
    InstagramDraft,
    LinkedInDraft,
    YouTubeDraft,
)

_PLATFORM_MODELS = {
    "instagram": InstagramDraft,
    "youtube": YouTubeDraft,
    "linkedin": LinkedInDraft,
}


class ContentGraphState(TypedDict, total=False):
    workspace_id: str
    draft_id: str
    request: dict[str, Any]
    provider: str
    platform: str
    seed_drafts: dict[str, Any]
    drafts: dict[str, Any]
    adapted: dict[str, Any]
    checks: dict[str, Any]
    review: dict[str, Any]
    outcome: str


def thread_id_for_draft(draft_id: UUID | str) -> str:
    """Derive the only checkpoint thread associated with a draft."""
    return f"content-draft:{UUID(str(draft_id))}"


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


def _check(state: ContentGraphState) -> dict[str, Any]:
    forbidden = [item.casefold() for item in ContentGenerationRequest.model_validate(state["request"]).brand_profile.forbidden_claims]
    platform = state.get("platform")
    if platform:
        draft = _PLATFORM_MODELS[platform].model_validate(state["adapted"][platform])
        if platform == "instagram":
            text = " ".join([draft.caption, *draft.hashtags, draft.call_to_action])
        elif platform == "youtube":
            text = f"{draft.title} {draft.script} {draft.description}"
        else:
            text = " ".join([draft.post, *draft.hashtags, draft.call_to_action])
        texts = {platform: text}
    else:
        drafts = ContentDrafts.model_validate(state["adapted"])
        texts = {
            "instagram": " ".join([drafts.instagram.caption, *drafts.instagram.hashtags, drafts.instagram.call_to_action]),
            "youtube": f"{drafts.youtube.title} {drafts.youtube.script} {drafts.youtube.description}",
            "linkedin": " ".join([drafts.linkedin.post, *drafts.linkedin.hashtags, drafts.linkedin.call_to_action]),
        }
    violations = [f"{platform}:{claim}" for platform, text in texts.items() for claim in forbidden if claim and claim in text.casefold()]
    if violations:
        raise ValueError("Generated content contains a forbidden claim.")
    return {"checks": {"passed": True, "platforms": list(texts)}}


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


def _build(checkpointer):
    graph = StateGraph(ContentGraphState)
    graph.add_node("input_validation", _validate)
    graph.add_node("draft_generation", _generate)
    graph.add_node("platform_adaptation", _adapt)
    graph.add_node("content_checks", _check)
    graph.add_node("human_review", _review)
    graph.add_node("approved", lambda _: {"outcome": "approved"})
    graph.add_node("rejected", lambda _: {"outcome": "rejected"})
    graph.add_edge(START, "input_validation")
    graph.add_edge("input_validation", "draft_generation")
    graph.add_edge("draft_generation", "platform_adaptation")
    graph.add_edge("platform_adaptation", "content_checks")
    graph.add_edge("content_checks", "human_review")
    graph.add_conditional_edges("human_review", _route, {"approved": "approved", "rejected": "rejected"})
    graph.add_edge("approved", END)
    graph.add_edge("rejected", END)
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


async def _run_with_checkpoint(path: str, thread_id: str, operation):
    checkpoint_path = Path(path).expanduser()
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    async with _serialize_thread(thread_id), AsyncSqliteSaver.from_conn_string(
        str(checkpoint_path)
    ) as saver:
        await _setup_saver(saver)
        return await operation(_build(saver))


async def start_content_graph(
    *, workspace_id: UUID | str, draft_id: UUID | str,
    request: ContentGenerationRequest | dict[str, Any], provider: str = "cloud",
    platform: str | None = None,
    seed_drafts: ContentDrafts | dict[str, Any] | None = None,
    checkpoint_path: str | None = None,
):
    """Run until the persisted human-review interrupt for this draft."""
    parsed = ContentGenerationRequest.model_validate(request)
    state: ContentGraphState = {
        "workspace_id": str(UUID(str(workspace_id))),
        "draft_id": str(UUID(str(draft_id))),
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
    config = {"configurable": {"thread_id": thread_id_for_draft(draft_id)}}

    async def start(graph):
        snapshot = await graph.aget_state(config)
        if snapshot.values:
            if snapshot.values.get("workspace_id") != state["workspace_id"]:
                raise ValueError("Checkpoint belongs to a different workspace.")
            if snapshot.values.get("draft_id") != state["draft_id"]:
                raise ValueError("Checkpoint belongs to a different draft.")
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
        thread_id_for_draft(draft_id),
        start,
    )


async def resume_content_graph(
    *, workspace_id: UUID | str, draft_id: UUID | str, decision: str,
    checkpoint_path: str | None = None,
):
    """Resume the draft's own checkpoint after the approval RPC succeeds."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    expected_workspace = str(UUID(str(workspace_id)))
    expected_draft = str(UUID(str(draft_id)))
    config = {"configurable": {"thread_id": thread_id_for_draft(expected_draft)}}

    async def resume(graph):
        snapshot = await graph.aget_state(config)
        values = snapshot.values
        if not values:
            return None
        if values.get("workspace_id") != expected_workspace or values.get("draft_id") != expected_draft:
            raise ValueError("No matching draft checkpoint exists for this workspace.")
        if not snapshot.next and values.get("outcome") == decision:
            return values
        if not snapshot.next or "human_review" not in snapshot.next:
            raise ValueError("Draft checkpoint is not waiting for human review.")
        return await graph.ainvoke(Command(resume={"decision": decision}), config)

    return await _run_with_checkpoint(
        checkpoint_path or settings.langgraph_checkpoint_path,
        thread_id_for_draft(expected_draft),
        resume,
    )
