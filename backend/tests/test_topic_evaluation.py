"""Tests for topic-clustering integrity validation and evaluation."""

from uuid import uuid4

import pytest

from app.nlp.topic_clustering import TopicClusteringResult
from app.nlp.topic_embeddings import EmbeddingBatch
from app.nlp.topic_evaluation import (
    TopicEvaluationResponseError,
    _calculate_silhouette_score,
    evaluate_topic_clustering,
)
from app.nlp.topic_models import (
    ClusterStatus,
    TopicCluster,
    TopicDocument,
    TopicInput,
    TopicKeyword,
)


@pytest.fixture
def topic_input() -> TopicInput:
    """Create a representative topic-analysis input."""
    return TopicInput(
        workspace_id=uuid4(),
        documents=[
            TopicDocument(
                document_id="doc-1",
                text="The delivery was very fast and reliable.",
                platform="instagram",
            ),
            TopicDocument(
                document_id="doc-2",
                text="Excellent delivery service and fast shipping.",
                platform="facebook",
            ),
            TopicDocument(
                document_id="doc-3",
                text="The product quality was disappointing.",
                platform="instagram",
            ),
            TopicDocument(
                document_id="doc-4",
                text="Poor quality and disappointing experience.",
                platform="facebook",
            ),
        ],
    )


@pytest.fixture
def valid_result() -> TopicClusteringResult:
    """Create a valid result with two assigned topics."""
    clusters = (
        TopicCluster(
            topic_id=0,
            status=ClusterStatus.ASSIGNED,
            document_ids=["doc-1", "doc-2"],
            document_count=2,
            keywords=[
                TopicKeyword(term="delivery", weight=1.0),
                TopicKeyword(term="fast", weight=0.8),
            ],
        ),
        TopicCluster(
            topic_id=1,
            status=ClusterStatus.ASSIGNED,
            document_ids=["doc-3", "doc-4"],
            document_count=2,
            keywords=[
                TopicKeyword(term="quality", weight=1.0),
                TopicKeyword(term="poor", weight=0.8),
            ],
        ),
    )

    return TopicClusteringResult(
        clusters=clusters,
        assignments={
            "doc-1": 0,
            "doc-2": 0,
            "doc-3": 1,
            "doc-4": 1,
        },
        document_count=4,
        topic_count=2,
        outlier_document_ids=(),
    )


@pytest.fixture
def valid_embeddings() -> EmbeddingBatch:
    """Create aligned two-dimensional test embeddings."""
    return EmbeddingBatch(
        model="test-embedding-model",
        dimension=2,
        vectors=(
            (1.0, 0.0),
            (0.9, 0.1),
            (0.0, 1.0),
            (0.1, 0.9),
        ),
    )


def test_valid_clustering_result_returns_evaluation(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    evaluation = evaluate_topic_clustering(topic_input, valid_result)

    assert evaluation.document_count == 4
    assert evaluation.clustered_document_count == 4
    assert evaluation.outlier_count == 0
    assert evaluation.cluster_count == 2
    assert evaluation.coverage == 1.0
    assert evaluation.outlier_rate == 0.0
    assert evaluation.average_cluster_size == 2.0
    assert evaluation.silhouette_score is None


def test_valid_result_calculates_silhouette_when_requested(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
    valid_embeddings: EmbeddingBatch,
) -> None:
    evaluation = evaluate_topic_clustering(
        topic_input,
        valid_result,
        embeddings=valid_embeddings,
        silhouette_calculator=lambda *_: 0.75,
    )

    assert evaluation.silhouette_score == 0.75


def test_missing_document_assignment_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    result = TopicClusteringResult(
        clusters=valid_result.clusters,
        assignments={
            "doc-1": 0,
            "doc-2": 0,
            "doc-3": 1,
        },
        document_count=4,
        topic_count=2,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="assignments"):
        evaluate_topic_clustering(topic_input, result)


def test_unexpected_document_assignment_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    result = TopicClusteringResult(
        clusters=valid_result.clusters,
        assignments={
            **valid_result.assignments,
            "unknown": 1,
        },
        document_count=4,
        topic_count=2,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="assignments"):
        evaluate_topic_clustering(topic_input, result)


def test_document_count_mismatch_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    result = TopicClusteringResult(
        clusters=valid_result.clusters,
        assignments=valid_result.assignments,
        document_count=3,
        topic_count=2,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="document count"):
        evaluate_topic_clustering(topic_input, result)


def test_duplicate_document_across_clusters_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    duplicate_cluster = TopicCluster(
        topic_id=2,
        status=ClusterStatus.ASSIGNED,
        document_ids=["doc-1"],
        document_count=1,
    )

    result = TopicClusteringResult(
        clusters=(*valid_result.clusters, duplicate_cluster),
        assignments={
            **valid_result.assignments,
            "doc-1": 2,
        },
        document_count=4,
        topic_count=3,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="multiple clusters"):
        evaluate_topic_clustering(topic_input, result)


def test_cluster_assignment_mismatch_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    result = TopicClusteringResult(
        clusters=valid_result.clusters,
        assignments={
            "doc-1": 1,
            "doc-2": 0,
            "doc-3": 1,
            "doc-4": 1,
        },
        document_count=4,
        topic_count=2,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="does not match"):
        evaluate_topic_clustering(topic_input, result)


def test_reported_topic_count_mismatch_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    result = TopicClusteringResult(
        clusters=valid_result.clusters,
        assignments=valid_result.assignments,
        document_count=4,
        topic_count=1,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="topic count"):
        evaluate_topic_clustering(topic_input, result)


def test_outlier_documents_are_counted_correctly(
    topic_input: TopicInput,
) -> None:
    clusters = (
        TopicCluster(
            topic_id=0,
            status=ClusterStatus.ASSIGNED,
            document_ids=["doc-1", "doc-2"],
            document_count=2,
        ),
        TopicCluster(
            topic_id=-1,
            status=ClusterStatus.OUTLIER,
            document_ids=["doc-3", "doc-4"],
            document_count=2,
        ),
    )

    result = TopicClusteringResult(
        clusters=clusters,
        assignments={
            "doc-1": 0,
            "doc-2": 0,
            "doc-3": -1,
            "doc-4": -1,
        },
        document_count=4,
        topic_count=1,
        outlier_document_ids=("doc-3", "doc-4"),
    )

    evaluation = evaluate_topic_clustering(topic_input, result)

    assert evaluation.document_count == 4
    assert evaluation.clustered_document_count == 2
    assert evaluation.outlier_count == 2
    assert evaluation.cluster_count == 1
    assert evaluation.coverage == 0.5
    assert evaluation.outlier_rate == 0.5
    assert evaluation.average_cluster_size == 2.0


def test_inconsistent_outlier_ids_are_rejected(
    topic_input: TopicInput,
) -> None:
    clusters = (
        TopicCluster(
            topic_id=-1,
            status=ClusterStatus.OUTLIER,
            document_ids=["doc-1"],
            document_count=1,
        ),
        TopicCluster(
            topic_id=0,
            status=ClusterStatus.ASSIGNED,
            document_ids=["doc-2", "doc-3", "doc-4"],
            document_count=3,
        ),
    )

    result = TopicClusteringResult(
        clusters=clusters,
        assignments={
            "doc-1": -1,
            "doc-2": 0,
            "doc-3": 0,
            "doc-4": 0,
        },
        document_count=4,
        topic_count=1,
        outlier_document_ids=(),
    )

    with pytest.raises(TopicEvaluationResponseError, match="outlier"):
        evaluate_topic_clustering(topic_input, result)


def test_inconsistent_cluster_status_is_rejected(
    topic_input: TopicInput,
) -> None:
    invalid_cluster = TopicCluster(
        topic_id=-1,
        status=ClusterStatus.ASSIGNED,
        document_ids=["doc-1"],
        document_count=1,
    )

    result = TopicClusteringResult(
        clusters=(invalid_cluster,),
        assignments={
            "doc-1": -1,
            "doc-2": -1,
            "doc-3": -1,
            "doc-4": -1,
        },
        document_count=4,
        topic_count=0,
        outlier_document_ids=(
            "doc-1",
            "doc-2",
            "doc-3",
            "doc-4",
        ),
    )

    with pytest.raises(TopicEvaluationResponseError, match="status"):
        evaluate_topic_clustering(topic_input, result)


def test_invalid_embedding_count_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    embeddings = EmbeddingBatch(
        model="test-model",
        dimension=2,
        vectors=((1.0, 0.0),),
    )

    with pytest.raises(TopicEvaluationResponseError, match="count"):
        evaluate_topic_clustering(
            topic_input,
            valid_result,
            embeddings=embeddings,
        )


def test_embedding_batch_rejects_inconsistent_dimensions() -> None:
    with pytest.raises(ValueError, match="dimensions are inconsistent"):
        EmbeddingBatch(
            model="test-model",
            dimension=3,
            vectors=(
                (1.0, 0.0),
                (0.9, 0.1),
                (0.0, 1.0),
                (0.1, 0.9),
            ),
        )


def test_non_finite_embedding_value_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
) -> None:
    embeddings = EmbeddingBatch(
        model="test-model",
        dimension=2,
        vectors=(
            (1.0, 0.0),
            (0.9, 0.1),
            (0.0, float("nan")),
            (0.1, 0.9),
        ),
    )

    with pytest.raises(TopicEvaluationResponseError, match="non-finite"):
        evaluate_topic_clustering(
            topic_input,
            valid_result,
            embeddings=embeddings,
        )


def test_invalid_silhouette_value_is_rejected(
    topic_input: TopicInput,
    valid_result: TopicClusteringResult,
    valid_embeddings: EmbeddingBatch,
) -> None:
    with pytest.raises(TopicEvaluationResponseError, match="invalid score"):
        evaluate_topic_clustering(
            topic_input,
            valid_result,
            embeddings=valid_embeddings,
            silhouette_calculator=lambda *_: 2.0,
        )


def test_single_topic_does_not_calculate_silhouette(
    topic_input: TopicInput,
    valid_embeddings: EmbeddingBatch,
) -> None:
    clusters = (
        TopicCluster(
            topic_id=0,
            status=ClusterStatus.ASSIGNED,
            document_ids=[
                "doc-1",
                "doc-2",
                "doc-3",
                "doc-4",
            ],
            document_count=4,
        ),
    )

    result = TopicClusteringResult(
        clusters=clusters,
        assignments={
            "doc-1": 0,
            "doc-2": 0,
            "doc-3": 0,
            "doc-4": 0,
        },
        document_count=4,
        topic_count=1,
        outlier_document_ids=(),
    )

    score = _calculate_silhouette_score(
        topic_input,
        result,
        valid_embeddings,
    )

    assert score is None


def test_all_outlier_result_has_zero_coverage(
    topic_input: TopicInput,
) -> None:
    clusters = (
        TopicCluster(
            topic_id=-1,
            status=ClusterStatus.OUTLIER,
            document_ids=[
                "doc-1",
                "doc-2",
                "doc-3",
                "doc-4",
            ],
            document_count=4,
        ),
    )

    result = TopicClusteringResult(
        clusters=clusters,
        assignments={
            "doc-1": -1,
            "doc-2": -1,
            "doc-3": -1,
            "doc-4": -1,
        },
        document_count=4,
        topic_count=0,
        outlier_document_ids=(
            "doc-1",
            "doc-2",
            "doc-3",
            "doc-4",
        ),
    )

    evaluation = evaluate_topic_clustering(topic_input, result)

    assert evaluation.clustered_document_count == 0
    assert evaluation.outlier_count == 4
    assert evaluation.cluster_count == 0
    assert evaluation.coverage == 0.0
    assert evaluation.outlier_rate == 1.0
    assert evaluation.average_cluster_size == 0.0
