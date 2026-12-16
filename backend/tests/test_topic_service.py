"""Tests for the end-to-end topic-analysis application service."""

import asyncio
from collections.abc import Sequence
from uuid import uuid4

import pytest

from app.nlp.topic_clustering import TopicClusteringResult
from app.nlp.topic_embeddings import EmbeddingBatch
from app.nlp.topic_models import (
    ClusterStatus,
    ThemeLabel,
    ThemeSource,
    TopicCluster,
    TopicDocument,
    TopicInput,
    TopicStatus,
)
from app.nlp.topic_service import (
    TopicAnalysisService,
    TopicServiceError,
    TopicServiceResponseError,
)


class FakeEmbeddingProvider:
    """Deterministic embedding provider for service tests."""

    def __init__(
        self,
        *,
        vectors: tuple[tuple[float, ...], ...] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.vectors = vectors
        self.error = error
        self.received_texts: list[str] = []

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch:
        self.received_texts = list(texts)

        if self.error is not None:
            raise self.error

        vectors = self.vectors or tuple((1.0, float(index + 1)) for index, _ in enumerate(texts))

        return EmbeddingBatch(
            model="test-embedding-model",
            dimension=len(vectors[0]) if vectors else 2,
            vectors=vectors,
        )


class FakeClusterer:
    """Deterministic clusterer with optional outlier assignments."""

    def __init__(
        self,
        *,
        outlier_last_document: bool = False,
        document_count_override: int | None = None,
        error: Exception | None = None,
    ) -> None:
        self.outlier_last_document = outlier_last_document
        self.document_count_override = document_count_override
        self.error = error
        self.called = False

    def cluster(
        self,
        topic_input: TopicInput,
        embeddings: EmbeddingBatch,
    ) -> TopicClusteringResult:
        self.called = True

        if self.error is not None:
            raise self.error

        document_ids = [document.document_id for document in topic_input.documents]

        if len(document_ids) != len(embeddings.vectors):
            raise ValueError("Test clusterer received misaligned input.")

        if self.outlier_last_document and len(document_ids) >= 2:
            assigned_ids = document_ids[:-1]
            outlier_ids = [document_ids[-1]]
        else:
            assigned_ids = document_ids
            outlier_ids = []

        clusters: list[TopicCluster] = []
        assignments: dict[str, int] = {}

        if assigned_ids:
            clusters.append(
                TopicCluster(
                    topic_id=0,
                    status=ClusterStatus.ASSIGNED,
                    document_ids=assigned_ids,
                    document_count=len(assigned_ids),
                )
            )
            assignments.update({document_id: 0 for document_id in assigned_ids})

        if outlier_ids:
            clusters.append(
                TopicCluster(
                    topic_id=-1,
                    status=ClusterStatus.OUTLIER,
                    document_ids=outlier_ids,
                    document_count=len(outlier_ids),
                )
            )
            assignments.update({document_id: -1 for document_id in outlier_ids})

        return TopicClusteringResult(
            clusters=tuple(clusters),
            assignments=assignments,
            document_count=(
                self.document_count_override
                if self.document_count_override is not None
                else len(document_ids)
            ),
            topic_count=1 if assigned_ids else 0,
            outlier_document_ids=tuple(outlier_ids),
        )


class FakeThemeLabeler:
    """Deterministic theme labeler for service tests."""

    async def label(
        self,
        cluster: TopicCluster,
        documents: Sequence[TopicDocument],
    ) -> ThemeLabel:
        del documents

        return ThemeLabel(
            name=f"Theme {cluster.topic_id}",
            description="A test theme describing a discovered feedback group.",
            source=ThemeSource.KEYWORDS,
            confidence=0.8,
            keywords=["feedback", "experience"],
        )


def make_input(
    *,
    texts: tuple[str, ...] = (
        "Customers appreciate the delivery experience.",
        "Customers appreciate the delivery service.",
    ),
    min_cluster_size: int = 2,
    min_topic_size: int = 2,
) -> TopicInput:
    """Build a valid topic input for tests."""
    return TopicInput(
        workspace_id=uuid4(),
        documents=[
            TopicDocument(
                document_id=f"doc-{index + 1}",
                text=text,
                post_id=f"post-{index + 1}",
                product_id="product-1",
                platform="instagram" if index == 0 else "facebook",
            )
            for index, text in enumerate(texts)
        ],
        min_cluster_size=min_cluster_size,
        min_topic_size=min_topic_size,
    )


def make_service(
    *,
    embedding_provider: FakeEmbeddingProvider | None = None,
    clusterer: FakeClusterer | None = None,
    labeler: FakeThemeLabeler | None = None,
    deduplicate: bool = False,
) -> TopicAnalysisService:
    """Build a service with deterministic dependencies."""
    return TopicAnalysisService(
        embedding_provider=embedding_provider or FakeEmbeddingProvider(),
        clusterer=clusterer or FakeClusterer(),
        labeler=labeler or FakeThemeLabeler(),
        deduplicate=deduplicate,
    )


def run(coroutine):
    """Run an async service operation without requiring pytest-asyncio."""
    return asyncio.run(coroutine)


def test_successful_analysis_returns_themes_and_evaluation() -> None:
    topic_input = make_input()
    service = make_service()

    result = run(service.analyze(topic_input))

    assert result.workspace_id == topic_input.workspace_id
    assert result.status == TopicStatus.OK
    assert result.document_count == 2
    assert len(result.themes) == 1
    assert result.themes[0].topic_id == 0
    assert result.themes[0].count == 2
    assert result.themes[0].percentage == 100.0
    assert result.themes[0].post_ids == ["post-1", "post-2"]
    assert result.themes[0].product_ids == ["product-1"]
    assert result.themes[0].platforms == {
        "facebook": 1,
        "instagram": 1,
    }
    assert result.evaluation.document_count == 2
    assert result.evaluation.clustered_document_count == 2
    assert result.evaluation.outlier_count == 0
    assert result.evaluation.coverage == 1.0
    assert result.warnings == []


def test_empty_input_returns_empty_result_without_calling_providers() -> None:
    topic_input = make_input(texts=())
    embedding_provider = FakeEmbeddingProvider()
    clusterer = FakeClusterer()

    service = make_service(
        embedding_provider=embedding_provider,
        clusterer=clusterer,
    )

    result = run(service.analyze(topic_input))

    assert result.status == TopicStatus.EMPTY
    assert result.document_count == 0
    assert result.themes == []
    assert result.clusters == []
    assert result.evaluation.document_count == 0
    assert result.evaluation.coverage == 0.0
    assert not clusterer.called
    assert embedding_provider.received_texts == []


def test_insufficient_documents_skip_embedding_and_clustering() -> None:
    topic_input = make_input(
        texts=("A single feedback document.",),
        min_cluster_size=2,
        min_topic_size=2,
    )

    embedding_provider = FakeEmbeddingProvider()
    clusterer = FakeClusterer()

    service = make_service(
        embedding_provider=embedding_provider,
        clusterer=clusterer,
    )

    result = run(service.analyze(topic_input))

    assert result.status == TopicStatus.INSUFFICIENT_DATA
    assert result.document_count == 1
    assert result.themes == []
    assert result.evaluation.document_count == 1
    assert result.evaluation.clustered_document_count == 0
    assert not clusterer.called
    assert embedding_provider.received_texts == []
    assert any("Insufficient usable documents" in warning for warning in result.warnings)


def test_duplicate_text_is_removed_and_reported() -> None:
    topic_input = make_input(
        texts=(
            "Excellent delivery and customer support.",
            "Excellent delivery and customer support.",
            "A different customer experience.",
        ),
    )

    embedding_provider = FakeEmbeddingProvider()
    service = make_service(
        embedding_provider=embedding_provider,
        deduplicate=True,
    )

    result = run(service.analyze(topic_input))

    assert result.document_count == 2
    assert len(embedding_provider.received_texts) == 2
    assert result.status == TopicStatus.PARTIAL
    assert len(result.themes) == 1
    assert any("duplicate text" in warning for warning in result.warnings)


def test_outlier_documents_are_excluded_from_named_themes() -> None:
    topic_input = make_input()

    clusterer = FakeClusterer(outlier_last_document=True)
    service = make_service(clusterer=clusterer)

    result = run(service.analyze(topic_input))

    assert result.status == TopicStatus.PARTIAL
    assert result.document_count == 2
    assert len(result.themes) == 1
    assert result.themes[0].count == 1
    assert result.evaluation.clustered_document_count == 1
    assert result.evaluation.outlier_count == 1
    assert result.evaluation.coverage == 0.5
    assert result.evaluation.outlier_rate == 0.5
    assert any("outlier" in warning for warning in result.warnings)


def test_embedding_failure_is_wrapped_as_service_error() -> None:
    topic_input = make_input()

    provider = FakeEmbeddingProvider(
        error=RuntimeError("provider unavailable"),
    )

    service = make_service(embedding_provider=provider)

    with pytest.raises(TopicServiceError, match="embedding generation failed"):
        run(service.analyze(topic_input))


def test_embedding_count_mismatch_is_rejected() -> None:
    topic_input = make_input()

    provider = FakeEmbeddingProvider(
        vectors=((1.0, 0.0),),
    )

    service = make_service(embedding_provider=provider)

    with pytest.raises(TopicServiceResponseError, match="number of vectors"):
        run(service.analyze(topic_input))


def test_clustering_failure_is_wrapped_as_service_error() -> None:
    topic_input = make_input()

    clusterer = FakeClusterer(
        error=RuntimeError("clustering unavailable"),
    )

    service = make_service(clusterer=clusterer)

    with pytest.raises(TopicServiceError, match="clustering failed"):
        run(service.analyze(topic_input))


def test_clustering_document_count_mismatch_is_rejected() -> None:
    topic_input = make_input()

    clusterer = FakeClusterer(document_count_override=99)
    service = make_service(clusterer=clusterer)

    with pytest.raises(TopicServiceResponseError, match="document count"):
        run(service.analyze(topic_input))


def test_service_rejects_missing_theme_labels() -> None:
    class MissingLabeler:
        async def label(self, cluster, documents):
            del cluster, documents
            raise RuntimeError("label generation failed")

    topic_input = make_input()

    service = make_service(labeler=MissingLabeler())

    with pytest.raises(TopicServiceError, match="theme labeling failed"):
        run(service.analyze(topic_input))


def test_service_propagates_cancellation() -> None:
    class CancelledEmbeddingProvider:
        async def embed(self, texts):
            del texts
            raise asyncio.CancelledError

    topic_input = make_input()

    service = make_service(
        embedding_provider=CancelledEmbeddingProvider(),
    )

    with pytest.raises(asyncio.CancelledError):
        run(service.analyze(topic_input))


def test_service_rejects_invalid_constructor_settings() -> None:
    with pytest.raises(ValueError, match="min_characters"):
        TopicAnalysisService(
            embedding_provider=FakeEmbeddingProvider(),
            clusterer=FakeClusterer(),
            labeler=FakeThemeLabeler(),
            min_characters=0,
        )

    with pytest.raises(ValueError, match="max_label_concurrency"):
        TopicAnalysisService(
            embedding_provider=FakeEmbeddingProvider(),
            clusterer=FakeClusterer(),
            labeler=FakeThemeLabeler(),
            max_label_concurrency=0,
        )
