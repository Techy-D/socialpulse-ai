import asyncio
import json

import pytest

from app.nlp.topic_labeling import (
    GeneratedThemeLabel,
    KeywordThemeLabeler,
    LLMThemeLabeler,
    ResilientThemeLabeler,
    ThemeLabelingResponseError,
    _keyword_fallback,
    _validate_generated_label,
    label_topic_clusters,
)
from app.nlp.topic_models import (
    ClusterStatus,
    ThemeSource,
    TopicCluster,
    TopicDocument,
    TopicKeyword,
)


def make_cluster(
    *,
    topic_id: int = 1,
    status: ClusterStatus = ClusterStatus.ASSIGNED,
    document_ids: list[str] | None = None,
    keywords: list[TopicKeyword] | None = None,
) -> TopicCluster:
    ids = document_ids if document_ids is not None else ["doc-1", "doc-2"]

    return TopicCluster(
        topic_id=topic_id,
        status=status,
        document_ids=ids,
        document_count=len(ids),
        keywords=keywords
        if keywords is not None
        else [
            TopicKeyword(term="delivery", weight=0.9),
            TopicKeyword(term="late", weight=0.8),
            TopicKeyword(term="shipping", weight=0.7),
        ],
    )


def make_documents() -> list[TopicDocument]:
    return [
        TopicDocument(
            document_id="doc-1",
            text="My delivery arrived late.",
            platform="instagram",
        ),
        TopicDocument(
            document_id="doc-2",
            text="Shipping took too long.",
            platform="facebook",
        ),
    ]


def valid_response(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Delayed Delivery",
        "description": "Customers discuss delays in receiving their orders.",
        "confidence": 0.9,
        "keywords": ["delivery", "late"],
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_llm_labeler_returns_validated_theme_label():
    async def fake_generate(*args, **kwargs):
        return {"content": json.dumps(valid_response())}

    labeler = LLMThemeLabeler(generate_function=fake_generate)

    result = await labeler.label(make_cluster(), make_documents())

    assert result.name == "Delayed Delivery"
    assert result.source == ThemeSource.LLM
    assert result.confidence == 0.9
    assert result.keywords == ["delivery", "late"]


@pytest.mark.asyncio
async def test_llm_labeler_uses_expected_gateway_contract():
    captured = {}

    async def fake_generate(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return {"content": json.dumps(valid_response())}

    labeler = LLMThemeLabeler(
        provider="cloud",
        generate_function=fake_generate,
    )

    await labeler.label(make_cluster(), make_documents())

    assert captured["kwargs"]["task"] == "topic_theme_labeling"
    assert captured["kwargs"]["provider"] == "cloud"
    assert captured["kwargs"]["response_model"] is GeneratedThemeLabel
    assert len(captured["messages"]) == 2


@pytest.mark.asyncio
async def test_llm_labeler_rejects_unknown_provider():
    with pytest.raises(ValueError, match="provider"):
        LLMThemeLabeler(provider="unknown")


@pytest.mark.asyncio
async def test_llm_labeler_rejects_outlier_cluster():
    labeler = LLMThemeLabeler(generate_function=None)

    with pytest.raises(ValueError, match="assigned"):
        await labeler.label(
            make_cluster(status=ClusterStatus.OUTLIER),
            make_documents(),
        )


@pytest.mark.asyncio
async def test_llm_labeler_rejects_missing_cluster_documents():
    labeler = LLMThemeLabeler(
        generate_function=lambda *args, **kwargs: None,
    )

    with pytest.raises(ValueError, match="No matching documents"):
        await labeler.label(
            make_cluster(),
            [
                TopicDocument(
                    document_id="unrelated",
                    text="Unrelated feedback.",
                )
            ],
        )


@pytest.mark.asyncio
async def test_llm_labeler_rejects_invalid_json():
    async def fake_generate(*args, **kwargs):
        return {"content": "not-json"}

    labeler = LLMThemeLabeler(generate_function=fake_generate)

    with pytest.raises(ThemeLabelingResponseError, match="schema"):
        await labeler.label(make_cluster(), make_documents())


@pytest.mark.asyncio
async def test_llm_labeler_rejects_non_mapping_gateway_result():
    async def fake_generate(*args, **kwargs):
        return "invalid"

    labeler = LLMThemeLabeler(generate_function=fake_generate)

    with pytest.raises(ThemeLabelingResponseError, match="response object"):
        await labeler.label(make_cluster(), make_documents())


@pytest.mark.asyncio
async def test_llm_labeler_rejects_missing_content():
    async def fake_generate(*args, **kwargs):
        return {}

    labeler = LLMThemeLabeler(generate_function=fake_generate)

    with pytest.raises(ThemeLabelingResponseError, match="JSON string"):
        await labeler.label(make_cluster(), make_documents())


def test_generated_label_rejects_extra_fields():
    payload = valid_response(unexpected="value")

    with pytest.raises(ThemeLabelingResponseError):
        _validate_generated_label(json.dumps(payload), make_cluster())


def test_generated_label_rejects_invalid_confidence():
    payload = valid_response(confidence=1.5)

    with pytest.raises(ThemeLabelingResponseError):
        _validate_generated_label(json.dumps(payload), make_cluster())


def test_generated_label_filters_unsupported_keywords():
    result = _validate_generated_label(
        json.dumps(valid_response(keywords=["delivery", "invented"])),
        make_cluster(),
    )

    assert result.keywords == ["delivery"]


def test_generated_label_uses_cluster_keywords_when_none_match():
    result = _validate_generated_label(
        json.dumps(valid_response(keywords=["invented"])),
        make_cluster(),
    )

    assert result.keywords == ["delivery", "late", "shipping"]


def test_keyword_fallback_is_deterministic():
    first = _keyword_fallback(make_cluster())
    second = _keyword_fallback(make_cluster())

    assert first == second
    assert first.source == ThemeSource.KEYWORDS
    assert first.name == "delivery & late"


def test_keyword_fallback_handles_missing_keywords():
    cluster = make_cluster(keywords=[])

    result = _keyword_fallback(cluster)

    assert result.name == "Unspecified theme 1"
    assert result.confidence == 0.0


@pytest.mark.asyncio
async def test_keyword_labeler_returns_fallback():
    result = await KeywordThemeLabeler().label(
        make_cluster(),
        make_documents(),
    )

    assert result.source == ThemeSource.KEYWORDS


@pytest.mark.asyncio
async def test_resilient_labeler_uses_fallback_on_provider_error():
    class BrokenLabeler:
        async def label(self, cluster, documents):
            raise RuntimeError("Provider unavailable")

    result = await ResilientThemeLabeler(BrokenLabeler()).label(
        make_cluster(),
        make_documents(),
    )

    assert result.source == ThemeSource.FALLBACK


@pytest.mark.asyncio
async def test_resilient_labeler_preserves_cancellation():
    class CancelledLabeler:
        async def label(self, cluster, documents):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await ResilientThemeLabeler(CancelledLabeler()).label(
            make_cluster(),
            make_documents(),
        )


@pytest.mark.asyncio
async def test_batch_labeling_skips_outliers():
    clusters = [
        make_cluster(topic_id=1),
        make_cluster(
            topic_id=-1,
            status=ClusterStatus.OUTLIER,
        ),
    ]

    result = await label_topic_clusters(
        clusters,
        make_documents(),
        labeler=KeywordThemeLabeler(),
    )

    assert list(result) == [1]


@pytest.mark.asyncio
async def test_batch_labeling_rejects_duplicate_topic_ids():
    clusters = [
        make_cluster(topic_id=1),
        make_cluster(topic_id=1),
    ]

    with pytest.raises(ValueError, match="unique"):
        await label_topic_clusters(
            clusters,
            make_documents(),
            labeler=KeywordThemeLabeler(),
        )


@pytest.mark.asyncio
async def test_batch_labeling_rejects_invalid_concurrency():
    with pytest.raises(ValueError, match="concurrency"):
        await label_topic_clusters(
            [],
            [],
            labeler=KeywordThemeLabeler(),
            max_concurrency=0,
        )
