"""BERTopic clustering adapter for SocialPulse feedback themes.

Clustering is deliberately separated from embedding generation and theme
labeling. The adapter accepts precomputed embeddings, delegates topic
discovery to BERTopic/HDBSCAN, and converts the result into stable domain
contracts.

BERTopic and HDBSCAN are optional runtime dependencies and are imported
lazily. Tests can inject compatible factories without installing either
package.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from app.nlp.topic_embeddings import EmbeddingBatch
from app.nlp.topic_models import (
    ClusterStatus,
    TopicCluster,
    TopicInput,
    TopicKeyword,
)


class ClusteringError(RuntimeError):
    """Base exception for topic-clustering failures."""


class ClusteringConfigurationError(ClusteringError):
    """Raised when clustering dependencies or configuration are unavailable."""


class ClusteringResponseError(ClusteringError):
    """Raised when the clustering model returns an invalid response."""


@dataclass(frozen=True, slots=True)
class TopicClusteringResult:
    """Stable result of clustering a set of feedback documents.

    Attributes:
        clusters: Domain-level clusters, including an outlier cluster when
            BERTopic assigns documents to topic ``-1``.
        assignments: Mapping from document ID to its BERTopic topic ID.
        document_count: Number of input documents.
        topic_count: Number of non-outlier topics.
        outlier_document_ids: IDs of documents assigned to topic ``-1``.
    """

    clusters: tuple[TopicCluster, ...]
    assignments: Mapping[str, int]
    document_count: int
    topic_count: int
    outlier_document_ids: tuple[str, ...]


class TopicClusterer(Protocol):
    """Contract implemented by topic-clustering providers."""

    def cluster(
        self,
        topic_input: TopicInput,
        embeddings: EmbeddingBatch,
    ) -> TopicClusteringResult:
        """Cluster documents using their precomputed embeddings."""
        ...


ModelFactory = Callable[..., Any]
HDBSCANFactory = Callable[..., Any]


def _load_bertopic_factory() -> ModelFactory:
    """Load BERTopic only when the production adapter is used."""
    try:
        from bertopic import BERTopic
    except ImportError as exc:
        raise ClusteringConfigurationError(
            "BERTopic is not installed. Install the optional topic-clustering "
            "dependencies before using BERTopicClusterer."
        ) from exc

    return BERTopic


def _load_hdbscan_factory() -> HDBSCANFactory:
    """Load HDBSCAN only when the production adapter is used."""
    try:
        from hdbscan import HDBSCAN
    except ImportError as exc:
        raise ClusteringConfigurationError(
            "HDBSCAN is not installed. Install the optional topic-clustering "
            "dependencies before using BERTopicClusterer."
        ) from exc

    return HDBSCAN


def _validate_inputs(
    topic_input: TopicInput,
    embeddings: EmbeddingBatch,
) -> None:
    """Validate document/embedding alignment before invoking BERTopic."""
    documents = topic_input.documents
    vectors = embeddings.vectors

    if not documents:
        raise ClusteringConfigurationError(
            "At least one document is required for topic clustering."
        )

    if len(documents) != len(vectors):
        raise ClusteringResponseError(
            "Document count does not match embedding count: "
            f"{len(documents)} documents and {len(vectors)} vectors."
        )

    if not embeddings.model.strip():
        raise ClusteringConfigurationError("Embedding model identifier must not be empty.")

    if not vectors:
        raise ClusteringResponseError("Embedding provider returned no vectors.")

    expected_dimension = embeddings.dimension
    if expected_dimension is None:
        expected_dimension = len(vectors[0])

    if expected_dimension <= 0:
        raise ClusteringResponseError("Embedding dimension must be a positive integer.")

    for index, vector in enumerate(vectors):
        if len(vector) != expected_dimension:
            raise ClusteringResponseError(
                f"Embedding at index {index} has dimension {len(vector)}; "
                f"expected {expected_dimension}."
            )

        if not all(math.isfinite(value) for value in vector):
            raise ClusteringResponseError(
                f"Embedding at index {index} contains a non-finite value."
            )


def _normalize_keywords(
    raw_keywords: Any,
    *,
    limit: int,
) -> list[TopicKeyword]:
    """Convert BERTopic keyword weights into normalized domain values.

    BERTopic c-TF-IDF scores are not guaranteed to be probabilities.
    Dividing by the largest positive score preserves relative ordering while
    mapping the weights into the domain contract's [0, 1] range.
    """
    if raw_keywords is None:
        return []

    if isinstance(raw_keywords, (str, bytes)):
        raise ClusteringResponseError("BERTopic returned keywords in an invalid format.")

    try:
        entries = list(raw_keywords)
    except TypeError as exc:
        raise ClusteringResponseError("BERTopic returned keywords in an invalid format.") from exc

    parsed: list[tuple[str, float]] = []

    for entry in entries[:limit]:
        if not isinstance(entry, Sequence) or isinstance(entry, (str, bytes)) or len(entry) < 2:
            raise ClusteringResponseError("Each BERTopic keyword must contain a term and a weight.")

        term, raw_weight = entry[0], entry[1]

        if not isinstance(term, str) or not term.strip():
            raise ClusteringResponseError("BERTopic returned an empty or invalid keyword.")

        if isinstance(raw_weight, bool):
            raise ClusteringResponseError("BERTopic returned a non-numeric keyword weight.")

        try:
            weight = float(raw_weight)
        except (TypeError, ValueError) as exc:
            raise ClusteringResponseError(
                "BERTopic returned a non-numeric keyword weight."
            ) from exc

        if not math.isfinite(weight) or weight < 0:
            raise ClusteringResponseError(
                "BERTopic keyword weights must be finite and non-negative."
            )

        parsed.append((term.strip(), weight))

    maximum = max((weight for _, weight in parsed), default=0.0)

    if maximum == 0:
        return [TopicKeyword(term=term, weight=0.0) for term, _ in parsed]

    return [TopicKeyword(term=term, weight=round(weight / maximum, 6)) for term, weight in parsed]


def _normalize_assignments(
    raw_assignments: Any,
    *,
    expected_count: int,
) -> list[int]:
    """Validate and normalize BERTopic's per-document topic assignments."""
    if raw_assignments is None:
        raise ClusteringResponseError("BERTopic returned no document assignments.")

    try:
        assignments = list(raw_assignments)
    except TypeError as exc:
        raise ClusteringResponseError(
            "BERTopic assignments must be an iterable of topic IDs."
        ) from exc

    if len(assignments) != expected_count:
        raise ClusteringResponseError(
            "BERTopic assignment count does not match document count: "
            f"{len(assignments)} assignments for {expected_count} documents."
        )

    normalized: list[int] = []

    for index, topic_id in enumerate(assignments):
        if isinstance(topic_id, bool) or not isinstance(topic_id, int):
            raise ClusteringResponseError(
                f"BERTopic assignment at index {index} is not an integer."
            )

        if topic_id < -1:
            raise ClusteringResponseError(f"BERTopic returned unsupported topic ID {topic_id}.")

        normalized.append(topic_id)

    return normalized


def _normalize_probabilities(
    raw_probabilities: Any,
    *,
    expected_count: int,
) -> list[float] | None:
    """Validate BERTopic's optional one-dimensional probability output."""
    if raw_probabilities is None:
        return None

    if isinstance(raw_probabilities, (str, bytes)):
        raise ClusteringResponseError("BERTopic probabilities are in an invalid format.")

    try:
        probabilities = list(raw_probabilities)
    except TypeError as exc:
        raise ClusteringResponseError("BERTopic probabilities must be iterable.") from exc

    if len(probabilities) != expected_count:
        raise ClusteringResponseError("BERTopic probability count does not match document count.")

    normalized: list[float] = []

    for index, probability in enumerate(probabilities):
        if isinstance(probability, bool):
            raise ClusteringResponseError(f"BERTopic probability at index {index} is invalid.")

        try:
            value = float(probability)
        except (TypeError, ValueError) as exc:
            raise ClusteringResponseError(
                f"BERTopic probability at index {index} is not numeric."
            ) from exc

        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ClusteringResponseError(
                f"BERTopic probability at index {index} must be between 0 and 1."
            )

        normalized.append(value)

    return normalized


class BERTopicClusterer:
    """BERTopic implementation of the provider-independent clusterer contract.

    Args:
        model_factory: Optional BERTopic-compatible factory. Primarily useful
            for tests and controlled dependency injection.
        hdbscan_factory: Optional HDBSCAN-compatible factory.
    """

    def __init__(
        self,
        *,
        model_factory: ModelFactory | None = None,
        hdbscan_factory: HDBSCANFactory | None = None,
    ) -> None:
        self._model_factory = model_factory
        self._hdbscan_factory = hdbscan_factory

    def cluster(
        self,
        topic_input: TopicInput,
        embeddings: EmbeddingBatch,
    ) -> TopicClusteringResult:
        """Fit BERTopic and return validated domain-level clusters."""
        _validate_inputs(topic_input, embeddings)

        model_factory = self._model_factory or _load_bertopic_factory()
        hdbscan_factory = self._hdbscan_factory or _load_hdbscan_factory()

        try:
            hdbscan_model = hdbscan_factory(
                min_cluster_size=topic_input.min_cluster_size,
                min_samples=None,
                metric="euclidean",
                cluster_selection_method="eom",
                prediction_data=False,
            )

            model = model_factory(
                language=topic_input.language,
                min_topic_size=topic_input.min_topic_size,
                top_n_words=topic_input.top_n_words,
                hdbscan_model=hdbscan_model,
                calculate_probabilities=False,
                verbose=False,
            )
        except ClusteringError:
            raise
        except Exception as exc:
            raise ClusteringConfigurationError(
                "Unable to initialize BERTopic/HDBSCAN with the supplied configuration."
            ) from exc

        texts = [document.text for document in topic_input.documents]
        vectors = np.asarray(embeddings.vectors, dtype=np.float32)

        try:
            raw_assignments, raw_probabilities = model.fit_transform(
                texts,
                embeddings=vectors,
            )
        except Exception as exc:
            raise ClusteringError("BERTopic failed while fitting the document embeddings.") from exc

        assignments = _normalize_assignments(
            raw_assignments,
            expected_count=len(topic_input.documents),
        )
        probabilities = _normalize_probabilities(
            raw_probabilities,
            expected_count=len(topic_input.documents),
        )

        document_ids = [document.document_id for document in topic_input.documents]

        grouped_documents: dict[int, list[str]] = defaultdict(list)
        grouped_probabilities: dict[int, list[float]] = defaultdict(list)

        for index, topic_id in enumerate(assignments):
            grouped_documents[topic_id].append(document_ids[index])

            if probabilities is not None and topic_id != -1:
                grouped_probabilities[topic_id].append(probabilities[index])

        clusters: list[TopicCluster] = []

        for topic_id in sorted(grouped_documents):
            cluster_document_ids = grouped_documents[topic_id]
            is_outlier = topic_id == -1

            if is_outlier:
                keywords: list[TopicKeyword] = []
                cluster_probability = None
            else:
                try:
                    raw_keywords = model.get_topic(topic_id)
                except Exception as exc:
                    raise ClusteringResponseError(
                        f"BERTopic could not provide keywords for topic {topic_id}."
                    ) from exc

                keywords = _normalize_keywords(
                    raw_keywords,
                    limit=topic_input.top_n_words,
                )

                topic_probabilities = grouped_probabilities.get(topic_id, [])
                cluster_probability = (
                    round(
                        sum(topic_probabilities) / len(topic_probabilities),
                        6,
                    )
                    if topic_probabilities
                    else None
                )

            clusters.append(
                TopicCluster(
                    topic_id=topic_id,
                    status=(ClusterStatus.OUTLIER if is_outlier else ClusterStatus.ASSIGNED),
                    document_ids=cluster_document_ids,
                    document_count=len(cluster_document_ids),
                    keywords=keywords,
                    representative_document_ids=[],
                    probability=cluster_probability,
                )
            )

        assignment_map = {
            document_id: topic_id
            for document_id, topic_id in zip(
                document_ids,
                assignments,
                strict=True,
            )
        }

        outlier_ids = tuple(grouped_documents.get(-1, []))

        return TopicClusteringResult(
            clusters=tuple(clusters),
            assignments=assignment_map,
            document_count=len(document_ids),
            topic_count=sum(1 for topic_id in grouped_documents if topic_id != -1),
            outlier_document_ids=outlier_ids,
        )
