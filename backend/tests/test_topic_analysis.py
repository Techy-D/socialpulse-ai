"""Tests for deterministic topic aggregation and evaluation."""

import pytest

from app.nlp.topic_analysis import (
    build_theme_comparisons,
    build_topic_themes,
    evaluate_clusters,
)
from app.nlp.topic_models import (
    ClusterStatus,
    ThemeLabel,
    ThemeSource,
    TopicCluster,
    TopicDocument,
)


@pytest.fixture
def documents():
    return [
        TopicDocument(
            document_id="d1",
            text="Delivery is too slow",
            post_id="p1",
            product_id="product-a",
            platform="instagram",
        ),
        TopicDocument(
            document_id="d2",
            text="Shipping took too long",
            post_id="p1",
            product_id="product-a",
            platform="instagram",
        ),
        TopicDocument(
            document_id="d3",
            text="Delivery arrived late",
            post_id="p2",
            product_id="product-b",
            platform="youtube",
        ),
        TopicDocument(
            document_id="d4",
            text="Great product quality",
            post_id="p3",
            product_id="product-b",
            platform="youtube",
        ),
    ]


@pytest.fixture
def clusters():
    return [
        TopicCluster(
            topic_id=0,
            status=ClusterStatus.ASSIGNED,
            document_ids=["d1", "d2", "d3"],
            document_count=3,
        ),
        TopicCluster(
            topic_id=-1,
            status=ClusterStatus.OUTLIER,
            document_ids=["d4"],
            document_count=1,
        ),
    ]


@pytest.fixture
def labels():
    return {
        0: ThemeLabel(
            name="Delivery delays",
            description="Customers report late deliveries and slow shipping.",
            source=ThemeSource.KEYWORDS,
            confidence=0.85,
            keywords=["delivery", "shipping", "late"],
        )
    }


def test_evaluation_calculates_coverage_and_outliers(clusters):
    result = evaluate_clusters(4, clusters)

    assert result.document_count == 4
    assert result.clustered_document_count == 3
    assert result.outlier_count == 1
    assert result.cluster_count == 1
    assert result.coverage == 0.75
    assert result.outlier_rate == 0.25
    assert result.average_cluster_size == 3.0


def test_evaluation_handles_empty_input():
    result = evaluate_clusters(0, [])

    assert result.coverage == 0
    assert result.outlier_rate == 0
    assert result.average_cluster_size == 0


def test_evaluation_rejects_cluster_totals_exceeding_documents():
    cluster = TopicCluster(
        topic_id=0,
        status=ClusterStatus.ASSIGNED,
        document_ids=["a", "b"],
        document_count=2,
    )

    with pytest.raises(ValueError, match="exceed"):
        evaluate_clusters(1, [cluster])


def test_comparisons_count_platform_post_and_product(documents):
    result = build_theme_comparisons(documents, ["d1", "d2", "d3"])

    platforms = {item.value: item.count for item in result if item.dimension == "platform"}
    posts = {item.value: item.count for item in result if item.dimension == "post"}
    products = {item.value: item.count for item in result if item.dimension == "product"}

    assert platforms == {"instagram": 2, "youtube": 1}
    assert posts == {"p1": 2, "p2": 1}
    assert products == {"product-a": 2, "product-b": 1}


def test_theme_builder_excludes_outliers(documents, clusters, labels):
    themes = build_topic_themes(documents, clusters, labels)

    assert len(themes) == 1
    assert themes[0].theme.name == "Delivery delays"
    assert themes[0].count == 3
    assert themes[0].percentage == 75.0
    assert themes[0].post_ids == ["p1", "p2"]
    assert themes[0].product_ids == ["product-a", "product-b"]


def test_theme_builder_sorts_by_count(documents):
    clusters = [
        TopicCluster(
            topic_id=1,
            status=ClusterStatus.ASSIGNED,
            document_ids=["d1"],
            document_count=1,
        ),
        TopicCluster(
            topic_id=2,
            status=ClusterStatus.ASSIGNED,
            document_ids=["d2", "d3", "d4"],
            document_count=3,
        ),
    ]
    labels = {
        topic_id: ThemeLabel(
            name=f"Theme {topic_id}",
            description="A sufficiently detailed theme description.",
            source=ThemeSource.FALLBACK,
        )
        for topic_id in (1, 2)
    }

    themes = build_topic_themes(documents, clusters, labels)

    assert [theme.topic_id for theme in themes] == [2, 1]
