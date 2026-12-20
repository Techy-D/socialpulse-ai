import pytest

from app.agents.compliance_checker import check_draft
from app.nlp.topic_embeddings import EmbeddingBatch

WS = "00000000-0000-0000-0000-000000000001"
BASE = {"title": "A title", "script": "A story", "description": "A description"}


class FakeProvider:
    model = "fake"

    def __init__(self, vectors):
        self.vectors = vectors

    async def embed(self, texts):
        return EmbeddingBatch(model=self.model, dimension=2, vectors=tuple(self.vectors[:len(texts)]))


class BrokenProvider:
    model = "fake"

    async def embed(self, texts):
        from app.nlp.topic_embeddings import EmbeddingError
        raise EmbeddingError("offline")


class InvalidProvider:
    async def embed(self, texts):
        return object()


class ShortProvider:
    async def embed(self, texts):
        return EmbeddingBatch(model="fake", dimension=2, vectors=((1.0, 0.0),))


class BuggyProvider:
    async def embed(self, texts):
        raise RuntimeError("programming defect")


@pytest.mark.asyncio
async def test_forbidden_and_unsubstantiated_claim_are_specific():
    result = await check_draft(workspace_id=WS, platform="youtube",
        draft={**BASE, "script": "Guaranteed 100% cure"}, forbidden_claims=["cure"])
    assert {v.code for v in result.violations} == {"forbidden_topic", "unsupported_claim"}
    assert next(v for v in result.violations if v.code == "unsupported_claim").severity == "review_required"


@pytest.mark.asyncio
async def test_duplicate_threshold_and_scope():
    refs = [{"id": "old", "workspace_id": WS, "platform": "youtube", "content": BASE}]
    provider = FakeProvider([(1., 0.), (.9, (1 - .9**2) ** .5)])
    result = await check_draft(workspace_id=WS, platform="youtube", draft=BASE,
        comparison_drafts=refs, embedding_provider=provider, threshold=.90)
    assert result.violations[0].code == "duplicate"
    assert result.violations[0].compared_draft_id == "old"
    below = await check_draft(workspace_id=WS, platform="youtube", draft=BASE,
        comparison_drafts=refs, embedding_provider=FakeProvider([(1., 0.), (.89, (1 - .89**2) ** .5)]))
    assert not any(v.code == "duplicate" for v in below.violations)
    isolated = await check_draft(workspace_id=WS, platform="youtube", draft=BASE,
        comparison_drafts=[{**refs[0], "workspace_id": "other"}], embedding_provider=provider)
    assert not isolated.violations


@pytest.mark.asyncio
async def test_youtube_limits_and_unconfigured_platform_limits():
    too_long = await check_draft(workspace_id=WS, platform="youtube",
        draft={**BASE, "title": "x" * 101})
    assert any(v.code == "platform_limit" and v.field == "title" for v in too_long.violations)
    instagram = await check_draft(workspace_id=WS, platform="instagram",
        draft={"caption": "x" * 10000, "hashtags": ["#x"] * 1000})
    assert not any(v.code == "platform_limit" for v in instagram.violations)


@pytest.mark.asyncio
async def test_missing_embeddings_report_review_required():
    refs = [{"id": "old", "workspace_id": WS, "platform": "youtube", "content": BASE}]
    result = await check_draft(workspace_id=WS, platform="youtube", draft=BASE, comparison_drafts=refs)
    assert result.violations[0].code == "duplicate_check_unavailable"


@pytest.mark.asyncio
async def test_embedding_provider_failure_is_review_required():
    refs = [{"id": "old", "workspace_id": WS, "platform": "youtube", "content": BASE}]
    result = await check_draft(workspace_id=WS, platform="youtube", draft=BASE,
        comparison_drafts=refs, embedding_provider=BrokenProvider())
    assert result.violations[0].code == "duplicate_check_unavailable"
    assert result.violations[0].severity == "review_required"
    for provider in (InvalidProvider(), ShortProvider()):
        invalid = await check_draft(workspace_id=WS, platform="youtube", draft=BASE,
            comparison_drafts=refs, embedding_provider=provider)
        assert invalid.violations[0].code == "duplicate_check_unavailable"


@pytest.mark.asyncio
async def test_unexpected_provider_programming_error_remains_visible():
    refs = [{"id": "old", "workspace_id": WS, "platform": "youtube", "content": BASE}]
    with pytest.raises(RuntimeError, match="programming defect"):
        await check_draft(workspace_id=WS, platform="youtube", draft=BASE,
            comparison_drafts=refs, embedding_provider=BuggyProvider())


@pytest.mark.asyncio
async def test_guaranteed_improvement_requires_review_without_claiming_false():
    result = await check_draft(workspace_id=WS, platform="youtube",
        draft={**BASE, "script": "Guaranteed improvement"})
    assert len(result.violations) == 1
    assert result.violations[0].code == "unsupported_claim"
    assert result.violations[0].severity == "review_required"
    assert "false" not in result.violations[0].reason.casefold()
