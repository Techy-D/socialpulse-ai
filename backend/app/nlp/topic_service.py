"""Application service for end-to-end feedback topic discovery.

This module orchestrates text preparation, embedding generation, topic
clustering, theme labeling, evaluation and result aggregation.

Provider implementations are injected through constructor dependencies.
The service does not depend directly on Gemini, BERTopic or a particular
LLM provider.

The service treats normalized, deduplicated documents as the analysis
population. Documents removed during preparation are reported as warnings.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.nlp.topic_analysis import build_topic_themes, evaluate_clusters
from app.nlp.topic_models import (
    TopicAnalysisResult,
    TopicInput,
    TopicStatus,
)
from app.nlp.topic_text import prepare_documents

if TYPE_CHECKING:
    from app.nlp.topic_clustering import (
        TopicClusterer,
        TopicClusteringResult,
    )
    from app.nlp.topic_embeddings import EmbeddingProvider
    from app.nlp.topic_labeling import ThemeLabeler

logger = logging.getLogger(__name__)


class TopicServiceError(RuntimeError):
    """Base exception for topic-analysis service failures."""


class TopicServiceConfigurationError(TopicServiceError):
    """Raised when the service is missing a required provider or setting."""


class TopicServiceResponseError(TopicServiceError):
    """Raised when a provider returns data inconsistent with its contract."""


class TopicAnalysisService:
    """Coordinate the complete topic-discovery pipeline.

    Args:
        embedding_provider: Provider responsible for generating embeddings.
        clusterer: Provider responsible for discovering topic clusters.
        labeler: Provider responsible for generating readable theme labels.
        deduplicate: Whether identical normalized text should be removed.
        min_characters: Minimum normalized text length accepted for analysis.
        max_label_concurrency: Maximum number of concurrent labeling calls.

    Notes:
        The clusterer is executed in a worker thread because BERTopic fitting
        is synchronous and may be computationally expensive. Embedding and
        labeling providers retain their asynchronous interfaces.
    """

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        clusterer: TopicClusterer,
        labeler: ThemeLabeler,
        deduplicate: bool = True,
        min_characters: int = 3,
        max_label_concurrency: int = 3,
    ) -> None:
        if min_characters < 1:
            raise ValueError("min_characters must be at least 1.")

        if max_label_concurrency < 1:
            raise ValueError("max_label_concurrency must be at least 1.")

        self.embedding_provider = embedding_provider
        self.clusterer = clusterer
        self.labeler = labeler
        self.deduplicate = deduplicate
        self.min_characters = min_characters
        self.max_label_concurrency = max_label_concurrency

    async def analyze(self, topic_input: TopicInput) -> TopicAnalysisResult:
        """Run the complete topic-analysis pipeline.

        Processing stages:
            1. Normalize and optionally deduplicate input documents.
            2. Return a valid empty or insufficient-data result when needed.
            3. Generate embeddings in document order.
            4. Cluster the documents using precomputed embeddings.
            5. Generate readable labels for assigned clusters.
            6. Evaluate clustering quality and structural integrity.
            7. Aggregate theme counts and metadata comparisons.

        Returns:
            A validated TopicAnalysisResult.

        Raises:
            TopicServiceResponseError: If a provider returns inconsistent
                document counts, assignments or labels.
            TopicServiceError: If a provider fails during processing.
            asyncio.CancelledError: Propagated when the caller cancels analysis.
        """
        prepared_documents, preparation_warnings = prepare_documents(
            topic_input.documents,
            deduplicate=self.deduplicate,
            min_characters=self.min_characters,
        )

        warnings = list(preparation_warnings)

        prepared_input = topic_input.model_copy(update={"documents": prepared_documents})

        document_count = len(prepared_documents)

        if document_count == 0:
            logger.info(
                "Topic analysis received no usable documents",
                extra={"workspace_id": str(topic_input.workspace_id)},
            )
            return self._build_empty_result(
                prepared_input,
                warnings=warnings,
                status=TopicStatus.EMPTY,
            )

        if document_count < prepared_input.min_cluster_size:
            warnings.append(
                "Insufficient usable documents for clustering: "
                f"received {document_count}, "
                f"minimum required is {prepared_input.min_cluster_size}."
            )

            logger.info(
                "Topic analysis skipped because the document count is below the configured minimum",
                extra={
                    "workspace_id": str(topic_input.workspace_id),
                    "document_count": document_count,
                    "minimum": prepared_input.min_cluster_size,
                },
            )

            return self._build_empty_result(
                prepared_input,
                warnings=warnings,
                status=TopicStatus.INSUFFICIENT_DATA,
            )

        embeddings = await self._generate_embeddings(prepared_documents)

        if len(embeddings.vectors) != document_count:
            raise TopicServiceResponseError(
                "Embedding provider returned a different number of vectors "
                "than the number of prepared documents."
            )

        try:
            clustering_result = await asyncio.to_thread(
                self.clusterer.cluster,
                prepared_input,
                embeddings,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "Topic clustering failed",
                extra={"workspace_id": str(topic_input.workspace_id)},
            )
            raise TopicServiceError("Topic clustering failed.") from exc

        if not isinstance(clustering_result.document_count, int):
            raise TopicServiceResponseError(
                "Clustering provider returned an invalid document count."
            )

        if clustering_result.document_count != document_count:
            raise TopicServiceResponseError(
                "Clustering provider returned a document count that does "
                "not match the prepared input."
            )

        labels = await self._generate_labels(
            clustering_result,
            prepared_documents,
        )

        expected_topic_ids = {
            cluster.topic_id for cluster in clustering_result.clusters if cluster.topic_id != -1
        }

        actual_topic_ids = set(labels)

        if actual_topic_ids != expected_topic_ids:
            missing = sorted(expected_topic_ids - actual_topic_ids)
            unexpected = sorted(actual_topic_ids - expected_topic_ids)

            raise TopicServiceResponseError(
                "Theme label results do not match the assigned clusters. "
                f"Missing: {missing}; unexpected: {unexpected}."
            )

        try:
            evaluation = await asyncio.to_thread(
                self._evaluate,
                prepared_input,
                clustering_result,
                embeddings,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "Topic evaluation failed",
                extra={"workspace_id": str(topic_input.workspace_id)},
            )
            raise TopicServiceError("Topic evaluation failed.") from exc

        themes = build_topic_themes(
            prepared_documents,
            clustering_result.clusters,
            labels,
        )

        if len(themes) != len(expected_topic_ids):
            raise TopicServiceResponseError(
                "Theme aggregation did not produce one theme for every assigned topic."
            )

        if evaluation.outlier_count:
            warnings.append(
                f"{evaluation.outlier_count} document(s) were classified "
                "as clustering outliers and were not assigned to a theme."
            )

        status = TopicStatus.PARTIAL if warnings or evaluation.outlier_count else TopicStatus.OK

        logger.info(
            "Topic analysis completed",
            extra={
                "workspace_id": str(topic_input.workspace_id),
                "document_count": document_count,
                "theme_count": len(themes),
                "outlier_count": evaluation.outlier_count,
                "status": status.value,
            },
        )

        return TopicAnalysisResult(
            workspace_id=topic_input.workspace_id,
            status=status,
            document_count=document_count,
            themes=themes,
            clusters=list(clustering_result.clusters),
            evaluation=evaluation,
            generated_at=datetime.now(UTC),
            warnings=warnings,
        )

    async def _generate_embeddings(self, documents):
        """Generate and validate embeddings for prepared documents."""
        texts = [document.text for document in documents]

        try:
            embeddings = await self.embedding_provider.embed(texts)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Topic embedding generation failed")
            raise TopicServiceError("Topic embedding generation failed.") from exc

        if not embeddings.model.strip():
            raise TopicServiceResponseError(
                "Embedding provider returned an empty model identifier."
            )

        if len(embeddings.vectors) != len(documents):
            raise TopicServiceResponseError(
                "Embedding provider returned an unexpected number of vectors."
            )

        return embeddings

    async def _generate_labels(
        self,
        clustering_result: TopicClusteringResult,
        documents,
    ):
        """Generate labels for assigned clusters."""
        from app.nlp.topic_labeling import label_topic_clusters

        try:
            return await label_topic_clusters(
                clustering_result.clusters,
                documents,
                labeler=self.labeler,
                max_concurrency=self.max_label_concurrency,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Topic theme labeling failed")
            raise TopicServiceError("Topic theme labeling failed.") from exc

    @staticmethod
    def _evaluate(
        topic_input: TopicInput,
        clustering_result: TopicClusteringResult,
        embeddings,
    ):
        """Validate clustering structure and calculate quality indicators."""
        from app.nlp.topic_evaluation import evaluate_topic_clustering

        return evaluate_topic_clustering(
            topic_input,
            clustering_result,
            embeddings=embeddings,
        )

    @staticmethod
    def _build_empty_result(
        topic_input: TopicInput,
        *,
        warnings: list[str],
        status: TopicStatus,
    ) -> TopicAnalysisResult:
        """Build a valid result when no clustering operation is necessary."""
        evaluation = evaluate_clusters(
            len(topic_input.documents),
            [],
        )

        return TopicAnalysisResult(
            workspace_id=topic_input.workspace_id,
            status=status,
            document_count=len(topic_input.documents),
            themes=[],
            clusters=[],
            evaluation=evaluation,
            generated_at=datetime.now(UTC),
            warnings=warnings,
        )
