import math
from types import SimpleNamespace

import pytest

from app.analytics.product_profile import ProductProfile
from app.analytics.product_relevance import (
    FACTOR_LABELS,
    EmbeddingRef,
    ProductRelevanceScorer,
    RelevanceConfig,
    RelevanceFactor,
    RelevanceWeights,
    SemanticCalibration,
    TrendCandidate,
)
from app.nlp.topic_models import TopicStatus

WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
OTHER_WORKSPACE_ID = "22222222-2222-2222-2222-222222222222"
PRODUCT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
MODEL = "test-model"


def make_product(**overrides):
    values = {
        "workspace_id": WORKSPACE_ID,
        "product_id": PRODUCT_ID,
        "name": "Trail Shoes",
        "description": None,
        "category": None,
        "keywords": ("trail running",),
    }
    values.update(overrides)
    return ProductProfile(**values)


def make_trend(trend_id="t1", **overrides):
    values = {"trend_id": trend_id, "workspace_id": WORKSPACE_ID, "keyword": "trail running"}
    values.update(overrides)
    return TrendCandidate(**values)


def ref(*vector, model=MODEL):
    return EmbeddingRef(model=model, vector=vector)


def momentum(label, confidence="high"):
    return {"momentum": label, "confidence": confidence}


def sentiment(positive=0, negative=0, neutral=0, low=0):
    counts = {
        "positive": positive,
        "negative": negative,
        "neutral": neutral,
        "low_confidence": low,
    }
    return {"distribution": {label: {"count": count} for label, count in counts.items()}}


def theme(name, docs, *, confidence=1.0, linked=None):
    """Theme evidence exposing only the attributes the scorer reads."""
    comparisons = []
    if linked is not None:
        comparisons = [{"dimension": "product", "value": PRODUCT_ID, "count": linked}]
    return SimpleNamespace(
        theme=SimpleNamespace(name=name, confidence=confidence),
        document_ids=[f"{name}-{i}" for i in range(docs)],
        product_ids=[] if linked is None else [PRODUCT_ID],
        comparisons=comparisons,
    )


def analysis(*themes, workspace_id=WORKSPACE_ID, status=TopicStatus.OK):
    return SimpleNamespace(workspace_id=workspace_id, status=status, themes=list(themes))


def score(trend=None, product=None, config=None, **kwargs):
    return ProductRelevanceScorer(config).score_trend(
        product or make_product(), trend or make_trend(), **kwargs
    )


def component(result, factor):
    return next(c for c in result.components if c.factor == factor)


# Weights


def test_default_weights():
    assert RelevanceWeights().as_mapping() == {
        RelevanceFactor.SEMANTIC_SIMILARITY: 30.0,
        RelevanceFactor.KEYWORD_CATEGORY: 25.0,
        RelevanceFactor.TREND_MOMENTUM: 20.0,
        RelevanceFactor.AUDIENCE_SENTIMENT: 15.0,
        RelevanceFactor.THEME_ALIGNMENT: 10.0,
    }


def test_custom_weights_change_the_score():
    config = RelevanceConfig(weights=RelevanceWeights(0, 50, 50, 0, 0))

    result = score(make_trend(classification=momentum("declining")), config=config)

    assert result.score == pytest.approx(57.5)


@pytest.mark.parametrize(
    "weights",
    [
        {"semantic_similarity": 29.0},
        {"semantic_similarity": 31.0},
        {"semantic_similarity": math.nan},
        {"semantic_similarity": math.inf},
        {"semantic_similarity": -math.inf},
        {"semantic_similarity": -10.0, "keyword_category": 65.0},
        {"semantic_similarity": True},
        {"semantic_similarity": "30"},
    ],
)
def test_invalid_weights_are_rejected(weights):
    with pytest.raises(ValueError):
        RelevanceWeights(**weights)


# Semantic similarity


@pytest.mark.parametrize(
    ("trend_vector", "expected"),
    [((1.0, 0.0), 100.0), ((1.0, 1.0), 70.71), ((0.0, 1.0), 0.0), ((-1.0, 0.0), 0.0)],
)
def test_semantic_similarity(trend_vector, expected):
    result = score(make_trend(embedding=ref(*trend_vector)), product_embedding=ref(1.0, 0.0))

    assert component(result, RelevanceFactor.SEMANTIC_SIMILARITY).score == pytest.approx(expected)


def test_semantic_calibration():
    config = RelevanceConfig(semantic=SemanticCalibration(floor=0.5, ceiling=1.0))

    result = score(
        make_trend(embedding=ref(1.0, 1.0)), config=config, product_embedding=ref(1.0, 0.0)
    )

    assert component(result, RelevanceFactor.SEMANTIC_SIMILARITY).score == pytest.approx(41.42)


@pytest.mark.parametrize(
    ("product_ref", "trend_ref", "reason"),
    [
        (None, ref(1.0, 0.0), "product embedding is not available"),
        (ref(1.0, 0.0), None, "trend embedding is not available"),
        (ref(1.0, 0.0), ref(1.0, 0.0, model="other"), "models differ"),
        (ref(1.0, 0.0), ref(1.0, 0.0, 0.0), "dimensions differ"),
    ],
)
def test_incomparable_embeddings_are_excluded(product_ref, trend_ref, reason):
    result = score(make_trend(embedding=trend_ref), product_embedding=product_ref)
    semantic = component(result, RelevanceFactor.SEMANTIC_SIMILARITY)

    assert not semantic.available
    assert semantic.score is None
    assert semantic.effective_weight == 0
    assert reason in semantic.detail
    assert result.score == pytest.approx(100.0)


# Keyword and category


@pytest.mark.parametrize(
    ("product", "trend", "expected"),
    [
        (make_product(name=None), make_trend(), 100.0),
        (make_product(name=None), make_trend(keyword="quantum computing"), 0.0),
        (
            make_product(name=None, keywords=("trail running shoes",)),
            make_trend(keyword="running shoes"),
            83.33,
        ),
        (
            make_product(name=None, keywords=("alpha",), description="beta"),
            make_trend(keyword="beta"),
            25.0,
        ),
        (
            make_product(name=None, category="Footwear"),
            make_trend(category="Footwear"),
            100.0,
        ),
        (
            make_product(name=None, category="Footwear"),
            make_trend(category="Finance"),
            70.0,
        ),
    ],
)
def test_keyword_category_score(product, trend, expected):
    result = score(trend, product)

    assert component(result, RelevanceFactor.KEYWORD_CATEGORY).score == pytest.approx(expected)


# Momentum


@pytest.mark.parametrize(
    ("label", "confidence", "expected"),
    [
        ("emerging", "high", 100.0),
        ("growing", "high", 85.0),
        ("growing", "moderate", 79.75),
        ("stable", "high", 50.0),
        ("declining", "high", 15.0),
        ("declining", "low", 27.25),
    ],
)
def test_momentum_score(label, confidence, expected):
    result = score(make_trend(classification=momentum(label, confidence)))

    assert component(result, RelevanceFactor.TREND_MOMENTUM).score == pytest.approx(expected)


@pytest.mark.parametrize(
    "classification",
    [None, momentum("insufficient_data"), momentum("unknown"), {"momentum": "growing"}],
)
def test_unusable_momentum_is_excluded(classification):
    result = score(make_trend(classification=classification))
    item = component(result, RelevanceFactor.TREND_MOMENTUM)

    assert item.score is None
    assert not item.available
    assert RelevanceFactor.TREND_MOMENTUM in result.missing_factors
    assert result.score == pytest.approx(100.0)


# Sentiment


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        (sentiment(positive=6, negative=2, neutral=2), 70.0),
        (sentiment(positive=6, negative=2, neutral=2, low=10), 60.0),
        (sentiment(negative=5), 0.0),
        (sentiment(neutral=5), 50.0),
    ],
)
def test_sentiment_score(evidence, expected):
    result = score(make_trend(sentiment=evidence))

    assert component(result, RelevanceFactor.AUDIENCE_SENTIMENT).score == pytest.approx(expected)


@pytest.mark.parametrize(
    "evidence",
    [None, {}, sentiment(positive=4, low=20), {"risk": {"level": "high", "score": 0.9}}],
)
def test_unusable_sentiment_is_excluded(evidence):
    result = score(make_trend(sentiment=evidence))

    assert component(result, RelevanceFactor.AUDIENCE_SENTIMENT).score is None


def test_sentiment_risk_does_not_affect_polarity():
    base = sentiment(positive=8, negative=2)
    risky = {**base, "risk": {"level": "high", "score": 1.0}, "risk_level": "high"}

    plain = score(make_trend(sentiment=base))
    flagged = score(make_trend(sentiment=risky))

    assert component(flagged, RelevanceFactor.AUDIENCE_SENTIMENT).score == pytest.approx(80.0)
    assert flagged.score == plain.score


# Theme alignment


@pytest.mark.parametrize(
    ("themes", "expected"),
    [
        ([theme("fit", 6, linked=6), theme("price", 4)], 60.0),
        ([theme("fit", 6, linked=3), theme("price", 4)], 30.0),
        ([theme("fit", 6, linked=50), theme("price", 4)], 60.0),
        ([theme("fit", 6, confidence=0.5, linked=6), theme("price", 4)], 42.86),
        ([theme("price", 10)], 0.0),
    ],
)
def test_theme_alignment_uses_product_linked_documents(themes, expected):
    result = score(make_trend(theme_analysis=analysis(*themes)))

    assert component(result, RelevanceFactor.THEME_ALIGNMENT).score == pytest.approx(expected)


def test_product_link_without_document_counts_earns_nothing():
    item = theme("fit", 10, linked=10)
    item.comparisons = []

    result = score(make_trend(theme_analysis=analysis(item)))

    assert component(result, RelevanceFactor.THEME_ALIGNMENT).score == 0


@pytest.mark.parametrize(
    "evidence",
    [
        analysis(theme("fit", 4, linked=4)),
        analysis(theme("fit", 10, linked=10), status=SimpleNamespace(value="failed")),
    ],
)
def test_unusable_theme_evidence_is_excluded(evidence):
    result = score(make_trend(theme_analysis=evidence))

    assert component(result, RelevanceFactor.THEME_ALIGNMENT).score is None


# Workspace isolation


def test_trend_from_another_workspace_is_rejected():
    with pytest.raises(ValueError, match="workspace"):
        score(make_trend(workspace_id=OTHER_WORKSPACE_ID))


def test_theme_analysis_from_another_workspace_is_rejected():
    evidence = analysis(theme("fit", 10, linked=10), workspace_id=OTHER_WORKSPACE_ID)

    with pytest.raises(ValueError, match="workspace"):
        score(make_trend(theme_analysis=evidence))


# Normalization


def test_missing_factor_weight_is_redistributed():
    result = score(make_trend(classification=momentum("declining")))
    keyword = component(result, RelevanceFactor.KEYWORD_CATEGORY)
    trend_momentum = component(result, RelevanceFactor.TREND_MOMENTUM)

    assert result.weight_coverage == pytest.approx(45.0)
    assert keyword.effective_weight == pytest.approx(55.56)
    assert trend_momentum.effective_weight == pytest.approx(44.44)
    assert result.score == pytest.approx(62.22)
    assert set(result.missing_factors) == {
        RelevanceFactor.SEMANTIC_SIMILARITY,
        RelevanceFactor.AUDIENCE_SENTIMENT,
        RelevanceFactor.THEME_ALIGNMENT,
    }


@pytest.mark.parametrize(
    ("trend", "config"),
    [
        (make_trend(keyword="the"), None),
        (make_trend(), RelevanceConfig(min_weight_coverage=50)),
    ],
)
def test_insufficient_evidence_gives_no_score(trend, config):
    result = score(trend, config=config)

    assert result.score is None
    assert result.status == "insufficient_data"
    assert "No relevance score" in result.explanation


# Explanation


def test_explanation_covers_all_factors_when_complete():
    trend = make_trend(
        embedding=ref(1.0, 0.0),
        classification=momentum("growing"),
        sentiment=sentiment(positive=10),
        theme_analysis=analysis(theme("fit", 10, linked=10)),
    )

    result = score(trend, product_embedding=ref(1.0, 0.0))

    assert result.weight_coverage == pytest.approx(100.0)
    assert result.missing_factors == ()
    assert sum(c.contribution for c in result.components) == pytest.approx(result.score, abs=0.02)
    assert all(label in result.explanation for label in FACTOR_LABELS.values())
    assert "trail running" in result.explanation
    assert "Trail Shoes" in result.explanation
    assert "Unavailable" not in result.explanation


def test_explanation_lists_missing_factors():
    result = score()

    assert "Unavailable and excluded" in result.explanation
    assert "redistributed" in result.explanation
    for factor in result.missing_factors:
        assert FACTOR_LABELS[factor] in result.explanation
        assert component(result, factor).detail in result.explanation


# Ranking


def test_trends_are_ranked_by_score_with_unscored_last():
    trends = [
        make_trend("unscored", keyword="the"),
        make_trend("low", keyword="quantum computing"),
        make_trend("high"),
    ]

    results = ProductRelevanceScorer().rank_trends(make_product(), trends)

    assert [r.trend_id for r in results] == ["high", "low", "unscored"]
    assert [r.rank for r in results] == [1, 2, None]


def test_equal_scores_prefer_higher_coverage_then_trend_id():
    trends = [
        make_trend("c"),
        make_trend("b"),
        make_trend("z", classification=momentum("emerging")),
    ]

    results = ProductRelevanceScorer().rank_trends(make_product(), trends)

    assert [r.trend_id for r in results] == ["z", "b", "c"]


def test_duplicate_trend_ids_are_rejected():
    with pytest.raises(ValueError, match="unique"):
        ProductRelevanceScorer().rank_trends(make_product(), [make_trend("a"), make_trend(" a ")])


def test_empty_trend_list():
    assert ProductRelevanceScorer().rank_trends(make_product(), []) == ()
