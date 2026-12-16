"""Tests for the BERTopic clustering adapter."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.nlp.topic_clustering import (
    BERTopicClusterer,
    ClusteringConfigurationError,
    ClusteringResponseError,
)
from app.nlp.topic_embeddings import EmbeddingBatch
from app.nlp.topic_models import ClusterStatus, TopicDocument, TopicInput


class FakeHDBSCAN:
    """Capture HDBSCAN configuration without importing the dependency."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs


class FakeBERTopic:
    """Predictable BERTopic test double."""

    def __init__(
        self,
        *,
        assignments=None,
        probabilities=None,
        keywords=None,
        **kwargs,
    ):
        self.kwargs = kwargs
        self.assignments = assignments or [0, 0, 1, -1]
        self.probabilities = probabilities
        self.keywords = keywords or {
            0: [("delivery", 2.0), ("quality", 1.0)],
            1: [("support", 4.0), ("response", 2.0)],
        }
        self.received_texts = None
        self.received_embeddings = None

    def fit_transform(self, texts, *, embeddings):
        self.received_texts = texts
        self.received_embeddings = embeddings
        return self.assignments, self.probabilities

    def get_topic(self, topic_id):
        return self.keywords.get(topic_id, [])


def make_input(document_count: int = 4) -> TopicInput:
    """Build a valid topic input with stable document ordering."""
    documents = [
        TopicDocument(
            document_id=f"doc-{index}",
            text=f"Customer feedback document {index}",
            platform="instagram",
            language="en",
        )
        for index in range(document_count)
    ]

    return TopicInput(
        workspace_id=uuid4(),
        documents=documents,
        min_cluster_size=2,
        min_topic_size=2,
        top_n_words=5,
        language="multilingual",
    )


def make_embeddings(document_count: int = 4) -> EmbeddingBatch:
    """Build deterministic embeddings aligned with make_input."""
    vectors = tuple(
        (float(index + 1), float(index + 2), float(index + 3)) for index in range(document_count)
    )

    return EmbeddingBatch(
        model="test-embedding-model",
        dimension=3,
        vectors=vectors,
    )


def make_clusterer(
    *,
    assignments=None,
    probabilities=None,
    keywords=None,
) -> BERTopicClusterer:
    """Create a clusterer with injectable fake dependencies."""

    def model_factory(**kwargs):
        return FakeBERTopic(
            assignments=assignments,
            probabilities=probabilities,
            keywords=keywords,
            **kwargs,
        )

    return BERTopicClusterer(
        model_factory=model_factory,
        hdbscan_factory=FakeHDBSCAN,
    )


def test_cluster_returns_topics_and_outliers():
    result = make_clusterer().cluster(make_input(), make_embeddings())

    assert result.document_count == 4
    assert result.topic_count == 2
    assert result.assignments == {
        "doc-0": 0,
        "doc-1": 0,
        "doc-2": 1,
        "doc-3": -1,
    }
    assert result.outlier_document_ids == ("doc-3",)

    assert len(result.clusters) == 3

    outlier = next(
        cluster for cluster in result.clusters if cluster.status == ClusterStatus.OUTLIER
    )
    assert outlier.topic_id == -1
    assert outlier.document_ids == ["doc-3"]
    assert outlier.keywords == []


def test_cluster_normalizes_keyword_weights():
    result = make_clusterer().cluster(make_input(), make_embeddings())

    topic_zero = next(cluster for cluster in result.clusters if cluster.topic_id == 0)

    assert [keyword.term for keyword in topic_zero.keywords] == [
        "delivery",
        "quality",
    ]
    assert [keyword.weight for keyword in topic_zero.keywords] == [
        1.0,
        0.5,
    ]


def test_cluster_aggregates_document_probabilities():
    clusterer = make_clusterer(
        probabilities=[0.8, 0.6, 0.9, 0.4],
    )

    result = clusterer.cluster(make_input(), make_embeddings())

    topic_zero = next(cluster for cluster in result.clusters if cluster.topic_id == 0)
    topic_one = next(cluster for cluster in result.clusters if cluster.topic_id == 1)

    assert topic_zero.probability == 0.7
    assert topic_one.probability == 0.9


def test_cluster_supports_missing_probabilities():
    result = make_clusterer(probabilities=None).cluster(
        make_input(),
        make_embeddings(),
    )

    assigned = [cluster for cluster in result.clusters if cluster.status == ClusterStatus.ASSIGNED]

    assert all(cluster.probability is None for cluster in assigned)


def test_cluster_preserves_document_order_within_topics():
    result = make_clusterer(
        assignments=[1, 0, 1, -1],
    ).cluster(make_input(), make_embeddings())

    topic_one = next(cluster for cluster in result.clusters if cluster.topic_id == 1)

    assert topic_one.document_ids == ["doc-0", "doc-2"]


def test_cluster_rejects_document_embedding_count_mismatch():
    with pytest.raises(ClusteringResponseError, match="does not match"):
        make_clusterer().cluster(
            make_input(document_count=4),
            make_embeddings(document_count=3),
        )


def test_embedding_batch_rejects_inconsistent_dimensions():
    with pytest.raises(ValueError, match="dimensions are inconsistent"):
        EmbeddingBatch(
            model="test-embedding-model",
            dimension=3,
            vectors=((1.0, 2.0),) * 4,
        )


def test_cluster_rejects_non_finite_embedding_values():
    embeddings = EmbeddingBatch(
        model="test-embedding-model",
        dimension=3,
        vectors=((1.0, float("nan"), 3.0),) * 4,
    )

    with pytest.raises(ClusteringResponseError, match="non-finite"):
        make_clusterer().cluster(make_input(), embeddings)


@pytest.mark.parametrize(
    "assignments",
    [
        [0, 0, 1],
        [0, 0, 1, -2],
        [0, 0, True, -1],
        [0, 0, "1", -1],
    ],
)
def test_cluster_rejects_invalid_assignments(assignments):
    with pytest.raises(ClusteringResponseError):
        make_clusterer(assignments=assignments).cluster(
            make_input(),
            make_embeddings(),
        )


@pytest.mark.parametrize(
    "probabilities",
    [
        [0.8, 0.6],
        [0.8, 0.6, 0.9, float("nan")],
        [0.8, 0.6, 0.9, 1.2],
        [0.8, 0.6, 0.9, True],
    ],
)
def test_cluster_rejects_invalid_probabilities(probabilities):
    with pytest.raises(ClusteringResponseError):
        make_clusterer(probabilities=probabilities).cluster(
            make_input(),
            make_embeddings(),
        )


def test_cluster_rejects_invalid_keyword_weights():
    clusterer = make_clusterer(
        keywords={
            0: [("delivery", -1.0)],
            1: [("support", 1.0)],
        }
    )

    with pytest.raises(ClusteringResponseError, match="non-negative"):
        clusterer.cluster(make_input(), make_embeddings())


def test_cluster_rejects_empty_documents():
    topic_input = TopicInput(
        workspace_id=uuid4(),
        documents=[],
    )
    embeddings = EmbeddingBatch(
        model="test-embedding-model",
        dimension=3,
        vectors=(),
    )

    with pytest.raises(ClusteringConfigurationError, match="At least one"):
        make_clusterer().cluster(topic_input, embeddings)


def test_cluster_supports_all_outlier_assignments():
    result = make_clusterer(
        assignments=[-1, -1, -1, -1],
    ).cluster(make_input(), make_embeddings())

    assert result.topic_count == 0
    assert result.outlier_document_ids == (
        "doc-0",
        "doc-1",
        "doc-2",
        "doc-3",
    )
    assert len(result.clusters) == 1
    assert result.clusters[0].status == ClusterStatus.OUTLIER


def test_embedding_batch_rejects_empty_model_name():
    with pytest.raises(ValueError, match="non-empty string"):
        EmbeddingBatch(
            model=" ",
            dimension=3,
            vectors=((1.0, 2.0, 3.0),) * 4,
        )
