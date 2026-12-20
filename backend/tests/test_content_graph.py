import asyncio
import json
from types import SimpleNamespace

import pytest

from app.agents import content_graph

WORKSPACE = "11111111-1111-1111-1111-111111111111"
DRAFT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER_DRAFT = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
REQUEST = {
    "brand_profile": {"brand_name": "Vivid Artworks", "forbidden_claims": ["guaranteed cure"]},
    "topic": "handmade jewellery",
}
DRAFTS = {
    "instagram": {"caption": "Handmade style", "hashtags": ["#craft"], "call_to_action": "Explore"},
    "youtube": {"title": "Making jewellery", "script": "A short making guide", "description": "Behind the scenes"},
    "linkedin": {"post": "Thoughtful design supports creators", "hashtags": ["#design"], "call_to_action": "Connect"},
}


@pytest.mark.asyncio
async def test_graph_pauses_persists_and_resumes_from_checkpoint(tmp_path, monkeypatch):
    calls = {"generation": 0}

    async def generate(request, *, provider="cloud"):
        calls["generation"] += 1
        return {"content": json.dumps(DRAFTS), "provider": "fake", "model": "fixture", "usage": {}}

    monkeypatch.setattr(content_graph, "generate_content_drafts", generate)
    path = str(tmp_path / "checkpoints.sqlite")
    paused = await content_graph.start_content_graph(
        workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, provider="fake", checkpoint_path=path
    )
    assert paused["drafts"] == DRAFTS
    assert paused["checks"]["passed"]
    assert calls["generation"] == 1
    config = {"configurable": {"thread_id": content_graph.thread_id_for_draft(DRAFT)}}
    async with content_graph.AsyncSqliteSaver.from_conn_string(path) as saver:
        await saver.setup()
        snapshot = await content_graph._build(saver).aget_state(config)
    assert snapshot.next == ("human_review",)

    resumed = await content_graph.resume_content_graph(
        workspace_id=WORKSPACE, draft_id=DRAFT, decision="approved", checkpoint_path=path
    )
    assert resumed["outcome"] == "approved"
    assert resumed["drafts"] == DRAFTS
    assert calls["generation"] == 1
    repeated_resume = await content_graph.resume_content_graph(
        workspace_id=WORKSPACE,
        draft_id=DRAFT,
        decision="approved",
        checkpoint_path=path,
    )
    assert repeated_resume["outcome"] == "approved"
    assert calls["generation"] == 1


@pytest.mark.asyncio
async def test_platform_seed_is_preserved_without_regenerating(tmp_path, monkeypatch):
    async def unexpected_generation(*args, **kwargs):
        pytest.fail("Persisted platform content should be reused")

    monkeypatch.setattr(content_graph, "generate_content_drafts", unexpected_generation)
    seed = {"instagram": DRAFTS["instagram"]}
    paused = await content_graph.start_content_graph(
        workspace_id=WORKSPACE,
        draft_id=DRAFT,
        request=REQUEST,
        platform="instagram",
        seed_drafts=seed,
        checkpoint_path=str(tmp_path / "platform.sqlite"),
    )
    interruption = paused["__interrupt__"][0].value
    assert paused["adapted"] == seed
    assert interruption["drafts"] == seed


@pytest.mark.asyncio
async def test_revision_checkpoint_isolated_and_matches_current_persisted_content(tmp_path, monkeypatch):
    async def unexpected_generation(*args, **kwargs):
        pytest.fail("Persisted revision content should be reused")

    monkeypatch.setattr(content_graph, "generate_content_drafts", unexpected_generation)
    path = str(tmp_path / "revision.sqlite")
    content = {"caption": "Revision two", "hashtags": ["#care"], "call_to_action": "Explore"}
    paused = await content_graph.start_content_graph(
        workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, platform="instagram",
        seed_drafts={"instagram": content}, content_revision=2, checkpoint_path=path,
    )
    assert content_graph.thread_id_for_draft(DRAFT, 2) != content_graph.thread_id_for_draft(DRAFT)
    assert paused["content_revision"] == 2
    checks = await content_graph.get_content_compliance_status(
        workspace_id=WORKSPACE, draft_id=DRAFT, content_revision=2,
        persisted_content=content, platform="instagram", checkpoint_path=path,
    )
    assert checks["passed"] is True
    with pytest.raises(content_graph.ComplianceCheckpointError, match="does not match"):
        await content_graph.get_content_compliance_status(
            workspace_id=WORKSPACE, draft_id=DRAFT, content_revision=2,
            persisted_content={**content, "caption": "different"}, platform="instagram", checkpoint_path=path,
        )
    assert await content_graph.resume_content_graph(
        workspace_id=WORKSPACE, draft_id=DRAFT, decision="approved", content_revision=1,
        checkpoint_path=path,
    ) is None


@pytest.mark.asyncio
async def test_missing_checkpoint_for_persisted_revision_fails_closed(tmp_path):
    with pytest.raises(content_graph.ComplianceCheckpointError, match="no compliance checkpoint"):
        await content_graph.get_content_compliance_status(
            workspace_id=WORKSPACE, draft_id=DRAFT, content_revision=2,
            persisted_content={"caption": "Saved", "hashtags": [], "call_to_action": ""},
            platform="instagram", checkpoint_path=str(tmp_path / "missing.sqlite"),
        )


@pytest.mark.asyncio
async def test_start_retries_a_checkpointed_failed_node_without_regenerating(
    tmp_path, monkeypatch
):
    generations = 0
    checks = 0

    async def generate(request, *, provider="cloud"):
        nonlocal generations
        generations += 1
        return {"content": json.dumps(DRAFTS), "provider": "fake", "model": "fixture", "usage": {}}

    original_check = content_graph._check

    def fail_check_once(state):
        nonlocal checks
        checks += 1
        if checks == 1:
            raise RuntimeError("temporary content check failure")
        return original_check(state)

    monkeypatch.setattr(content_graph, "generate_content_drafts", generate)
    monkeypatch.setattr(content_graph, "_check", fail_check_once)
    path = str(tmp_path / "recover-node.sqlite")
    with pytest.raises(RuntimeError, match="temporary"):
        await content_graph.start_content_graph(
            workspace_id=WORKSPACE,
            draft_id=DRAFT,
            request=REQUEST,
            checkpoint_path=path,
        )

    paused = await content_graph.start_content_graph(
        workspace_id=WORKSPACE,
        draft_id=DRAFT,
        request=REQUEST,
        checkpoint_path=path,
    )
    assert paused["checks"]["passed"]
    assert generations == 1
    assert checks == 2


@pytest.mark.asyncio
async def test_concurrent_same_thread_start_generates_once(tmp_path, monkeypatch):
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_generate(request, *, provider="cloud"):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"content": json.dumps(DRAFTS), "provider": "fake", "model": "fixture", "usage": {}}

    monkeypatch.setattr(content_graph, "generate_content_drafts", slow_generate)
    path = str(tmp_path / "same-thread.sqlite")
    first = asyncio.create_task(
        content_graph.start_content_graph(
            workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, checkpoint_path=path
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    second = asyncio.create_task(
        content_graph.start_content_graph(
            workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, checkpoint_path=path
        )
    )
    await asyncio.sleep(0.02)
    assert calls == 1
    release.set()
    first_result, second_result = await asyncio.wait_for(
        asyncio.gather(first, second), timeout=10
    )
    assert calls == 1
    assert first_result["drafts"] == second_result["drafts"] == DRAFTS


@pytest.mark.asyncio
async def test_different_threads_can_generate_concurrently(tmp_path, monkeypatch):
    calls = 0
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def concurrent_generate(request, *, provider="cloud"):
        nonlocal calls
        calls += 1
        if calls == 2:
            both_started.set()
        await release.wait()
        return {"content": json.dumps(DRAFTS), "provider": "fake", "model": "fixture", "usage": {}}

    monkeypatch.setattr(content_graph, "generate_content_drafts", concurrent_generate)
    path = str(tmp_path / "different-threads.sqlite")
    first = asyncio.create_task(
        content_graph.start_content_graph(
            workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, checkpoint_path=path
        )
    )
    second = asyncio.create_task(
        content_graph.start_content_graph(
            workspace_id=WORKSPACE,
            draft_id=OTHER_DRAFT,
            request=REQUEST,
            checkpoint_path=path,
        )
    )
    await asyncio.wait_for(both_started.wait(), timeout=5)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    assert calls == 2


@pytest.mark.asyncio
async def test_rejection_terminates_and_wrong_draft_cannot_resume(tmp_path, monkeypatch):
    async def generate(request, *, provider="cloud"):
        return {"content": json.dumps(DRAFTS), "provider": "fake", "model": "fixture", "usage": {}}

    monkeypatch.setattr(content_graph, "generate_content_drafts", generate)
    path = str(tmp_path / "checkpoints.sqlite")
    await content_graph.start_content_graph(workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, checkpoint_path=path)

    other_draft_resume = await content_graph.resume_content_graph(
        workspace_id=WORKSPACE,
        draft_id=OTHER_DRAFT,
        decision="approved",
        checkpoint_path=path,
    )
    assert other_draft_resume is None
    with pytest.raises(ValueError, match="this workspace"):
        await content_graph.resume_content_graph(
            workspace_id="22222222-2222-2222-2222-222222222222",
            draft_id=DRAFT,
            decision="approved",
            checkpoint_path=path,
        )
    with pytest.raises(ValueError, match="decision"):
        await content_graph.resume_content_graph(workspace_id=WORKSPACE, draft_id=DRAFT, decision="yes", checkpoint_path=path)
    rejected = await content_graph.resume_content_graph(
        workspace_id=WORKSPACE, draft_id=DRAFT, decision="rejected", checkpoint_path=path
    )
    assert rejected["outcome"] == "rejected"
    assert rejected["drafts"] == DRAFTS


@pytest.mark.asyncio
async def test_forbidden_claim_fails_before_review(tmp_path, monkeypatch):
    bad = {**DRAFTS, "instagram": {**DRAFTS["instagram"], "caption": "Guaranteed cure"}}

    async def generate(request, *, provider="cloud"):
        return {"content": json.dumps(bad), "provider": "fake", "model": "fixture", "usage": {}}

    monkeypatch.setattr(content_graph, "generate_content_drafts", generate)
    result = await content_graph.start_content_graph(
            workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST, checkpoint_path=str(tmp_path / "graph.sqlite")
        )
    assert result["checks"]["passed"] is False
    assert result["outcome"] == "compliance_blocked"
    assert result["checks"]["violations"][0]["code"] == "forbidden_topic"


@pytest.mark.asyncio
async def test_review_required_claim_is_visible_in_human_review(tmp_path, monkeypatch):
    uncertain = {**DRAFTS, "youtube": {**DRAFTS["youtube"], "script": "Guaranteed improvement"}}

    async def generate(request, *, provider="cloud"):
        return {"content": json.dumps(uncertain), "provider": "fake", "model": "fixture", "usage": {}}

    monkeypatch.setattr(content_graph, "generate_content_drafts", generate)
    result = await content_graph.start_content_graph(
        workspace_id=WORKSPACE, draft_id=DRAFT, request=REQUEST,
        checkpoint_path=str(tmp_path / "review-required.sqlite"),
    )
    interrupt_payload = result["__interrupt__"][0].value
    assert interrupt_payload["checks"]["passed"] is True
    assert any(v["code"] == "unsupported_claim" and v["severity"] == "review_required"
        for v in interrupt_payload["checks"]["violations"])


@pytest.mark.asyncio
@pytest.mark.parametrize("checks", [
    None,
    "malformed",
    {"passed": "true", "violations": []},
    {"passed": False, "violations": []},
    {"passed": True, "violations": [{"severity": "blocking"}]},
])
async def test_present_checkpoint_with_invalid_compliance_fails_closed(monkeypatch, tmp_path, checks):
    values = {"workspace_id": WORKSPACE, "draft_id": DRAFT}
    if checks is not None:
        values["checks"] = checks
    snapshot = SimpleNamespace(values=values, metadata={"source": "loop"}, next=(), created_at="now")

    class Graph:
        async def aget_state(self, config):
            assert config["configurable"]["thread_id"] == content_graph.thread_id_for_draft(DRAFT)
            return snapshot

    async def run(_path, _thread, operation):
        return await operation(Graph())

    monkeypatch.setattr(content_graph, "_run_with_checkpoint", run)
    checkpoint = tmp_path / "present.sqlite"
    checkpoint.touch()
    with pytest.raises(content_graph.ComplianceCheckpointError):
        await content_graph.get_content_compliance_status(workspace_id=WORKSPACE, draft_id=DRAFT,
            checkpoint_path=str(checkpoint))


@pytest.mark.asyncio
async def test_missing_checkpoint_thread_preserves_legacy_path(monkeypatch, tmp_path):
    snapshot = SimpleNamespace(values={}, metadata=None, next=(), created_at=None)

    class Graph:
        async def aget_state(self, _config): return snapshot

    async def run(_path, _thread, operation): return await operation(Graph())

    monkeypatch.setattr(content_graph, "_run_with_checkpoint", run)
    checkpoint = tmp_path / "present.sqlite"
    checkpoint.touch()
    assert await content_graph.get_content_compliance_status(workspace_id=WORKSPACE,
        draft_id=DRAFT, checkpoint_path=str(checkpoint)) is None
