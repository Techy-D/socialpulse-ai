"""Integrity validation and quality evaluation for topic-clustering results.

Basic coverage and cluster metrics remain centralized in topic_analysis.
This module adds structural validation of the clustering result and an
optional silhouette-score calculation.

Silhouette scoring is deliberately optional: it requires scikit-learn and
is skipped when embeddings are unavailable or the cluster distribution
cannot support a meaningful calculation.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING

from app.nlp.topic_analysis import evaluate_clusters
from app.nlp.topic_models import ClusterStatus, TopicEvaluation

if TYPE_CHECKING:
    from app.nlp.topic_clustering import TopicClusteringResult
    from app.nlp.topic_embeddings import EmbeddingBatch
    from app.nlp.topic_models import TopicInput


class TopicEvaluationError(RuntimeError):
    """Base exception for topic-evaluation failures."""


class TopicEvaluationResponseError(TopicEvaluationError):
    """Raised when a clustering result violates its domain contract."""


def _validate_clustering_result(
    topic_input: TopicInput,
    result: TopicClusteringResult,
) -> None:
    """Verify that every input document has exactly one consistent assignment."""
    document_ids = [document.document_id for document in topic_input.documents]
    expected_ids = set(document_ids)

    if len(document_ids) != len(expected_ids):
        raise TopicEvaluationResponseError("Topic input contains duplicate document identifiers.")

    if result.document_count != len(document_ids):
        raise TopicEvaluationResponseError(
            "Clustering document count does not match the input document count."
        )

    assignment_ids = set(result.assignments)
    if assignment_ids != expected_ids:
        missing = sorted(expected_ids - assignment_ids)
        unexpected = sorted(assignment_ids - expected_ids)
        raise TopicEvaluationResponseError(
            "Clustering assignments do not match the input documents. "
            f"Missing: {missing}; unexpected: {unexpected}."
        )

    cluster_ids = [cluster.topic_id for cluster in result.clusters]
    if len(cluster_ids) != len(set(cluster_ids)):
        raise TopicEvaluationResponseError("Clustering result contains duplicate topic IDs.")

    seen_document_ids: set[str] = set()
    observed_outliers: set[str] = set()
    non_outlier_topic_ids: set[int] = set()

    for cluster in result.clusters:
        if cluster.topic_id < -1:
            raise TopicEvaluationResponseError(f"Unsupported topic ID {cluster.topic_id}.")

        cluster_document_ids = list(cluster.document_ids)

        if not cluster_document_ids:
            raise TopicEvaluationResponseError(f"Topic {cluster.topic_id} contains no documents.")

        if len(cluster_document_ids) != len(set(cluster_document_ids)):
            raise TopicEvaluationResponseError(
                f"Topic {cluster.topic_id} contains duplicate document IDs."
            )

        if cluster.document_count != len(cluster_document_ids):
            raise TopicEvaluationResponseError(
                f"Topic {cluster.topic_id} document count does not match its document ID list."
            )

        is_outlier = cluster.topic_id == -1

        expected_status = ClusterStatus.OUTLIER if is_outlier else ClusterStatus.ASSIGNED

        if cluster.status != expected_status:
            raise TopicEvaluationResponseError(
                f"Topic {cluster.topic_id} has an inconsistent cluster status."
            )

        if not is_outlier:
            non_outlier_topic_ids.add(cluster.topic_id)

        for document_id in cluster_document_ids:
            if document_id not in expected_ids:
                raise TopicEvaluationResponseError(
                    f"Topic {cluster.topic_id} references unknown document {document_id!r}."
                )

            if document_id in seen_document_ids:
                raise TopicEvaluationResponseError(
                    f"Document {document_id!r} appears in multiple clusters."
                )

            seen_document_ids.add(document_id)

            if is_outlier:
                observed_outliers.add(document_id)

    # Validate assignments only after checking duplicate cluster membership.
    for cluster in result.clusters:
        for document_id in cluster.document_ids:
            if result.assignments[document_id] != cluster.topic_id:
                raise TopicEvaluationResponseError(
                    f"Assignment for document {document_id!r} does not match "
                    f"its cluster topic ID {cluster.topic_id}."
                )

    missing_cluster_documents = expected_ids - seen_document_ids
    if missing_cluster_documents:
        raise TopicEvaluationResponseError(
            "Some input documents are not represented in the clusters: "
            f"{sorted(missing_cluster_documents)}."
        )

    if result.topic_count != len(non_outlier_topic_ids):
        raise TopicEvaluationResponseError(
            "Reported topic count does not match the non-outlier clusters."
        )

    reported_outliers = set(result.outlier_document_ids)
    if reported_outliers != observed_outliers:
        raise TopicEvaluationResponseError(
            "Reported outlier document IDs do not match the outlier cluster."
        )

    assignment_outliers = {
        document_id for document_id, topic_id in result.assignments.items() if topic_id == -1
    }

    if assignment_outliers != observed_outliers:
        raise TopicEvaluationResponseError(
            "Outlier assignments do not match the outlier cluster documents."
        )


def _validate_embeddings(
    topic_input: TopicInput,
    embeddings: EmbeddingBatch,
) -> None:
    """Validate embedding alignment and numeric values before scoring."""
    documents = topic_input.documents
    vectors = embeddings.vectors

    if len(documents) != len(vectors):
        raise TopicEvaluationResponseError(
            "Embedding count does not match the input document count."
        )

    if not vectors:
        raise TopicEvaluationResponseError(
            "Cannot evaluate embeddings because no vectors were supplied."
        )

    dimension = embeddings.dimension or len(vectors[0])

    if dimension <= 0:
        raise TopicEvaluationResponseError("Embedding dimension must be a positive integer.")

    for index, vector in enumerate(vectors):
        if len(vector) != dimension:
            raise TopicEvaluationResponseError(
                f"Embedding at index {index} has dimension {len(vector)}; expected {dimension}."
            )

        if not all(math.isfinite(value) for value in vector):
            raise TopicEvaluationResponseError(
                f"Embedding at index {index} contains a non-finite value."
            )


def _calculate_silhouette_score(
    topic_input: TopicInput,
    result: TopicClusteringResult,
    embeddings: EmbeddingBatch,
) -> float | None:
    """Calculate silhouette score for assigned documents when meaningful.

    Outliers are excluded because they do not represent a discovered topic.
    A score is not calculated when fewer than two assigned topics exist or
    when every assigned document would form its own topic.
    """
    _validate_embeddings(topic_input, embeddings)

    document_ids = [document.document_id for document in topic_input.documents]

    assigned_indices = [
        index
        for index, document_id in enumerate(document_ids)
        if result.assignments[document_id] != -1
    ]

    labels = [result.assignments[document_ids[index]] for index in assigned_indices]

    label_counts = Counter(labels)
    sample_count = len(labels)
    cluster_count = len(label_counts)

    if cluster_count < 2 or cluster_count >= sample_count:
        return None

    vectors = [list(embeddings.vectors[index]) for index in assigned_indices]

    try:
        from sklearn.metrics import silhouette_score
    except ImportError:
        return None

    try:
        score = float(silhouette_score(vectors, labels))
    except (TypeError, ValueError) as exc:
        raise TopicEvaluationResponseError(
            "Silhouette scoring failed for the supplied embeddings and labels."
        ) from exc

    if not math.isfinite(score) or not -1.0 <= score <= 1.0:
        raise TopicEvaluationResponseError("Silhouette scoring returned an invalid score.")

    return round(score, 6)


def evaluate_topic_clustering(
    topic_input: TopicInput,
    result: TopicClusteringResult,
    *,
    embeddings: EmbeddingBatch | None = None,
    silhouette_calculator: Callable[
        [TopicInput, TopicClusteringResult, EmbeddingBatch],
        float | None,
    ] = _calculate_silhouette_score,
) -> TopicEvaluation:
    """Validate a clustering result and calculate its evaluation metrics.

    Args:
        topic_input: Original documents and clustering configuration.
        result: Result returned by the configured TopicClusterer.
        embeddings: Optional embeddings used for silhouette scoring.
        silhouette_calculator: Injectable scoring function for tests or
            alternative evaluation implementations.

    Returns:
        A validated TopicEvaluation domain model.

    Raises:
        TopicEvaluationResponseError: If result assignments, clusters,
            counts, outliers, or supplied embeddings are inconsistent.
    """
    _validate_clustering_result(topic_input, result)

    silhouette: float | None = None

    if embeddings is not None:
        try:
            silhouette = silhouette_calculator(
                topic_input,
                result,
                embeddings,
            )
        except TopicEvaluationError:
            raise
        except (TypeError, ValueError) as exc:
            raise TopicEvaluationResponseError("Silhouette scoring failed.") from exc

        if silhouette is not None:
            if isinstance(silhouette, bool):
                raise TopicEvaluationResponseError("Silhouette scoring returned an invalid score.")

            try:
                silhouette = float(silhouette)
            except (TypeError, ValueError) as exc:
                raise TopicEvaluationResponseError(
                    "Silhouette scoring returned a non-numeric score."
                ) from exc

            if not math.isfinite(silhouette) or not -1.0 <= silhouette <= 1.0:
                raise TopicEvaluationResponseError("Silhouette scoring returned an invalid score.")

    try:
        return evaluate_clusters(
            result.document_count,
            result.clusters,
            silhouette_score=silhouette,
        )
    except (TypeError, ValueError) as exc:
        raise TopicEvaluationResponseError(
            "Unable to calculate topic-clustering evaluation metrics."
        ) from exc
