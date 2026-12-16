"""Deterministic aggregation and evaluation helpers for topic analysis."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from app.nlp.topic_models import (
    ClusterStatus,
    ThemeComparison,
    ThemeLabel,
    TopicCluster,
    TopicDocument,
    TopicEvaluation,
    TopicTheme,
)


def evaluate_clusters(
    document_count: int,
    clusters: Sequence[TopicCluster],
    *,
    silhouette_score: float | None = None,
) -> TopicEvaluation:
    """Calculate coverage, outlier rate and cluster-size indicators."""

    if document_count < 0:
        raise ValueError("document_count cannot be negative")

    clustered = sum(
        cluster.document_count for cluster in clusters if cluster.status == ClusterStatus.ASSIGNED
    )
    outliers = sum(
        cluster.document_count for cluster in clusters if cluster.status == ClusterStatus.OUTLIER
    )

    if clustered + outliers > document_count:
        raise ValueError("cluster totals exceed document_count")

    return TopicEvaluation(
        document_count=document_count,
        clustered_document_count=clustered,
        outlier_count=outliers,
        cluster_count=sum(1 for cluster in clusters if cluster.status == ClusterStatus.ASSIGNED),
        coverage=clustered / document_count if document_count else 0.0,
        outlier_rate=outliers / document_count if document_count else 0.0,
        average_cluster_size=(
            clustered / sum(1 for cluster in clusters if cluster.status == ClusterStatus.ASSIGNED)
            if any(cluster.status == ClusterStatus.ASSIGNED for cluster in clusters)
            else 0.0
        ),
        silhouette_score=silhouette_score,
    )


def build_theme_comparisons(
    documents: Sequence[TopicDocument],
    document_ids: Sequence[str],
) -> list[ThemeComparison]:
    """Build platform, post and product counts for a theme.

    Percentages are calculated within each dimension, not across unrelated
    dimensions. This prevents platform totals from being mixed with product
    or post totals.
    """

    selected_ids = set(document_ids)
    selected = [doc for doc in documents if doc.document_id in selected_ids]

    dimensions: dict[str, Counter[str]] = {
        "platform": Counter(),
        "post": Counter(),
        "product": Counter(),
    }

    for document in selected:
        if document.platform:
            dimensions["platform"][document.platform] += 1
        if document.post_id:
            dimensions["post"][document.post_id] += 1
        if document.product_id:
            dimensions["product"][document.product_id] += 1

    comparisons: list[ThemeComparison] = []

    for dimension, counts in dimensions.items():
        total = sum(counts.values())
        for value, count in sorted(counts.items()):
            comparisons.append(
                ThemeComparison(
                    dimension=dimension,
                    value=value,
                    count=count,
                    percentage=(count / total * 100.0) if total else 0.0,
                )
            )

    return comparisons


def build_topic_themes(
    documents: Sequence[TopicDocument],
    clusters: Sequence[TopicCluster],
    labels: dict[int, ThemeLabel],
) -> list[TopicTheme]:
    """Combine cluster assignments, labels and metadata into API-ready themes."""

    document_map = {doc.document_id: doc for doc in documents}
    total = len(documents)
    themes: list[TopicTheme] = []

    for cluster in clusters:
        if cluster.status != ClusterStatus.ASSIGNED:
            continue

        label = labels.get(cluster.topic_id)
        if label is None:
            continue

        selected = [
            document_map[document_id]
            for document_id in cluster.document_ids
            if document_id in document_map
        ]

        post_ids = sorted({doc.post_id for doc in selected if doc.post_id})
        product_ids = sorted({doc.product_id for doc in selected if doc.product_id})
        platform_counts = Counter(doc.platform for doc in selected if doc.platform)

        themes.append(
            TopicTheme(
                topic_id=cluster.topic_id,
                theme=label,
                count=len(selected),
                percentage=(len(selected) / total * 100.0) if total else 0.0,
                document_ids=[doc.document_id for doc in selected],
                post_ids=post_ids,
                product_ids=product_ids,
                platforms=dict(sorted(platform_counts.items())),
                comparisons=build_theme_comparisons(
                    documents,
                    [doc.document_id for doc in selected],
                ),
            )
        )

    return sorted(themes, key=lambda theme: (-theme.count, theme.topic_id))
