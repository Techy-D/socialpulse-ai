"""Explainable product-to-trend relevance scoring.

Pure and I/O-free: callers supply the product profile, embeddings and the
per-trend evidence already produced by the existing pipelines (embeddings,
trend classification, trend sentiment, topic themes). Every component is
normalized to 0-100; unavailable factors are excluded and their weight is
redistributed proportionally across the available ones.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from typing import Any, Literal, NamedTuple
from uuid import UUID

from app.analytics.product_profile import ProductProfile
from app.nlp.topic_embeddings import EmbeddingBatch, EmbeddingVector
from app.nlp.topic_models import TopicAnalysisResult, TopicStatus
from app.nlp.trend_models import TrendClassification

SCORING_VERSION = "1.0"
_NEUTRAL = 50.0
_DESCRIPTION_CREDIT = 0.5  # A trend term found only in the description counts half.
_STOP_WORDS = frozenset({"a", "an", "and", "for", "in", "of", "our", "the", "to", "with"})


class RelevanceFactor(StrEnum):
    SEMANTIC_SIMILARITY = "semantic_similarity"
    KEYWORD_CATEGORY = "keyword_category"
    TREND_MOMENTUM = "trend_momentum"
    AUDIENCE_SENTIMENT = "audience_sentiment"
    THEME_ALIGNMENT = "theme_alignment"


FACTOR_LABELS: dict[RelevanceFactor, str] = {
    RelevanceFactor.SEMANTIC_SIMILARITY: "semantic similarity",
    RelevanceFactor.KEYWORD_CATEGORY: "keyword/category alignment",
    RelevanceFactor.TREND_MOMENTUM: "trend momentum",
    RelevanceFactor.AUDIENCE_SENTIMENT: "audience sentiment",
    RelevanceFactor.THEME_ALIGNMENT: "audience theme alignment",
}


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _check_number(name: str, value: Any, low: float, high: float) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise ValueError(f"{name} must be a finite number between {low:g} and {high:g}")


@dataclass(frozen=True, slots=True)
class RelevanceWeights:
    """Factor weights in percent; they must total exactly 100."""

    semantic_similarity: float = 30.0
    keyword_category: float = 25.0
    trend_momentum: float = 20.0
    audience_sentiment: float = 15.0
    theme_alignment: float = 10.0

    def __post_init__(self) -> None:
        total = 0.0
        for factor in RelevanceFactor:
            value = getattr(self, factor.value)
            _check_number(f"{factor.value} weight", value, 0, 100)
            total += value
        if not math.isclose(total, 100.0, abs_tol=1e-6):
            raise ValueError(f"weights must total 100, got {total:g}")

    def as_mapping(self) -> dict[RelevanceFactor, float]:
        return {factor: float(getattr(self, factor.value)) for factor in RelevanceFactor}


@dataclass(frozen=True, slots=True)
class SemanticCalibration:
    """Linear cosine-to-score mapping; tune the range per embedding model."""

    floor: float = 0.0
    ceiling: float = 1.0

    def __post_init__(self) -> None:
        _check_number("floor", self.floor, -1, 1)
        _check_number("ceiling", self.ceiling, -1, 1)
        if self.floor >= self.ceiling:
            raise ValueError("floor must be lower than ceiling")


@dataclass(frozen=True, slots=True)
class MomentumSettings:
    """Momentum label scores (0-100) and confidence shrinkage toward neutral (0-1)."""

    emerging: float = 100.0
    growing: float = 85.0
    stable: float = 50.0
    declining: float = 15.0
    high_confidence: float = 1.0
    moderate_confidence: float = 0.85
    low_confidence: float = 0.65

    def __post_init__(self) -> None:
        for name in ("emerging", "growing", "stable", "declining"):
            _check_number(name, getattr(self, name), 0, 100)
        for name in ("high_confidence", "moderate_confidence", "low_confidence"):
            _check_number(name, getattr(self, name), 0, 1)


@dataclass(frozen=True, slots=True)
class RelevanceConfig:
    weights: RelevanceWeights = RelevanceWeights()
    semantic: SemanticCalibration = SemanticCalibration()
    momentum: MomentumSettings = MomentumSettings()
    keyword_share: float = 0.7  # Keyword share inside the keyword/category factor.
    min_sentiment_samples: int = 5  # Confident reactions required for sentiment.
    min_theme_documents: int = 5  # Theme evidence documents required for alignment.
    min_weight_coverage: float = 0.0  # Percent of weight that must be available to score.

    def __post_init__(self) -> None:
        _check_number("keyword_share", self.keyword_share, 0, 1)
        _check_number("min_weight_coverage", self.min_weight_coverage, 0, 100)
        for name in ("min_sentiment_samples", "min_theme_documents"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EmbeddingRef:
    """A vector with the model that produced it; the dimension is its actual length."""

    model: str
    vector: EmbeddingVector

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Embedding model must be a non-empty string.")
        if not isinstance(self.vector, tuple) or not self.vector:
            raise ValueError("Embedding vector must be a non-empty tuple.")
        for value in self.vector:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("Embedding vector must contain only numbers.")
            if not math.isfinite(value):
                raise ValueError("Embedding vector cannot contain NaN or infinite values.")
        if not any(value != 0 for value in self.vector):
            raise ValueError("Embedding vector cannot contain only zeros.")

    @classmethod
    def from_batch(cls, batch: EmbeddingBatch, index: int) -> EmbeddingRef:
        """Take one vector from an EmbeddingBatch produced by an EmbeddingProvider."""
        return cls(model=batch.model, vector=batch.vectors[index])


@dataclass(frozen=True, slots=True)
class TrendCandidate:
    """A trend and the evidence available for scoring it.

    ``classification`` is a TrendClassification (or its ``to_dict()``),
    ``sentiment`` a TrendSentimentResult, ``theme_analysis`` a TopicAnalysisResult.
    Missing evidence makes that factor unavailable.
    """

    trend_id: str
    workspace_id: str
    keyword: str
    related_terms: tuple[str, ...] = ()
    category: str | None = None
    embedding: EmbeddingRef | None = None
    classification: TrendClassification | Mapping[str, Any] | None = None
    sentiment: Mapping[str, Any] | None = None
    theme_analysis: TopicAnalysisResult | None = None

    def __post_init__(self) -> None:
        for name in ("trend_id", "workspace_id", "keyword"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(self.related_terms, tuple):
            raise TypeError("related_terms must be a tuple of strings")


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ComponentScore:
    factor: RelevanceFactor
    score: float | None  # 0-100, None when unavailable.
    configured_weight: float  # Percent.
    effective_weight: float  # Percent after redistribution; 0 when unavailable.
    contribution: float  # Points added to the final score.
    available: bool
    detail: str  # Basis of the score, or why it is unavailable.


@dataclass(frozen=True, slots=True)
class TrendRelevanceResult:
    trend_id: str
    workspace_id: str
    product_id: str
    keyword: str
    rank: int | None
    score: float | None  # 0-100, None when it cannot be scored.
    status: Literal["ok", "insufficient_data"]
    components: tuple[ComponentScore, ...]
    missing_factors: tuple[RelevanceFactor, ...]
    weight_coverage: float  # Percent of configured weight that was available.
    explanation: str
    scoring_version: str = SCORING_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


class _Raw(NamedTuple):
    score: float | None
    detail: str


def _unavailable(reason: str) -> _Raw:
    return _Raw(None, reason)


def _get(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _tokens(value: str | None) -> tuple[str, ...]:
    """Casefolded word tokens; letters, marks and digits are kept (Devanagari-safe)."""
    if not isinstance(value, str):
        return ()
    text = "".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in value.casefold())
    return tuple(
        token
        for token in text.split()
        if (len(token) > 1 or not token.isascii()) and token not in _STOP_WORDS
    )


def _phrase(value: str | None) -> str:
    return " ".join(_tokens(value))


def _contains(a: str, b: str) -> bool:
    """True when either phrase occurs in the other on word boundaries."""
    return f" {a} " in f" {b} " or f" {b} " in f" {a} "


def _phrase_match(trend_phrase: str, product_phrase: str) -> float:
    """1.0 for equal phrases; 0.5-1.0 when a multi-word phrase contains the other."""
    if trend_phrase == product_phrase:
        return 1.0
    if not _contains(trend_phrase, product_phrase):
        return 0.0
    short, long_ = sorted((trend_phrase.split(), product_phrase.split()), key=len)
    if len(short) < 2:  # A lone contained word is left to token overlap.
        return 0.0
    return 0.5 + 0.5 * len(short) / len(long_)


def _product_document_count(comparisons: Sequence[Any], target: str) -> int:
    """Documents a theme attributes to the product, from its "product" comparisons."""
    total = 0
    for comparison in comparisons or ():
        dimension = str(_get(comparison, "dimension") or "").strip().casefold()
        value = str(_get(comparison, "value") or "").strip().casefold()
        count = _get(comparison, "count")
        if (
            dimension == "product"
            and value == target
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count > 0
        ):
            total += count
    return total


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = math.fsum(x * y for x, y in zip(a, b))
    norm = math.sqrt(math.fsum(x * x for x in a)) * math.sqrt(math.fsum(y * y for y in b))
    return _clamp(dot / norm, -1.0, 1.0)


def _same_workspace(left: str, right: str | UUID) -> bool:
    return UUID(str(left)) == UUID(str(right))


# --------------------------------------------------------------------------
# Scorer
# --------------------------------------------------------------------------


class ProductRelevanceScorer:
    def __init__(self, config: RelevanceConfig | None = None) -> None:
        self._config = config or RelevanceConfig()

    # -- factors ----------------------------------------------------------

    def _semantic(self, product: EmbeddingRef | None, trend: EmbeddingRef | None) -> _Raw:
        if product is None:
            return _unavailable("product embedding is not available")
        if trend is None:
            return _unavailable("trend embedding is not available")

        product_model, trend_model = product.model.strip(), trend.model.strip()
        if product_model != trend_model:
            return _unavailable(f"embedding models differ ('{product_model}' vs '{trend_model}')")
        if len(product.vector) != len(trend.vector):
            return _unavailable(
                f"embedding dimensions differ ({len(product.vector)} vs {len(trend.vector)})"
            )

        cosine = _cosine(product.vector, trend.vector)
        calibration = self._config.semantic
        scaled = (cosine - calibration.floor) / (calibration.ceiling - calibration.floor)
        return _Raw(
            _clamp(scaled * 100.0),
            f"cosine similarity {cosine:.3f} ({product_model}, {len(product.vector)} dimensions)",
        )

    def _keyword_category(self, product: ProductProfile, trend: TrendCandidate) -> _Raw:
        trend_phrases = [
            p for p in (_phrase(t) for t in (trend.keyword, *trend.related_terms)) if p
        ]
        trend_tokens = {token for phrase in trend_phrases for token in phrase.split()}
        if not trend_tokens:
            return _unavailable("trend has no usable keyword terms")

        keyword_part = self._keyword_part(product, trend_phrases, trend_tokens)
        category_part = self._category_part(product, trend, trend_tokens)
        parts = [part for part in (keyword_part, category_part) if part is not None]
        if not parts:
            return _unavailable("product has no keywords, name or category to compare")

        if keyword_part is not None and category_part is not None:
            share = self._config.keyword_share
            score = share * keyword_part[0] + (1 - share) * category_part[0]
        else:
            score = parts[0][0]
        return _Raw(score * 100.0, "; ".join(part[1] for part in parts))

    @staticmethod
    def _keyword_part(
        product: ProductProfile, trend_phrases: list[str], trend_tokens: set[str]
    ) -> tuple[float, str] | None:
        product_phrases = {
            p for p in (_phrase(k) for k in (*product.keywords, product.name or "")) if p
        }
        core_tokens = {token for phrase in product_phrases for token in phrase.split()}
        description_tokens = set(_tokens(product.description)) - core_tokens
        if not core_tokens and not description_tokens:
            return None

        phrase_score, phrase_note = 0.0, ""
        for trend_phrase in trend_phrases:
            for product_phrase in sorted(product_phrases):
                match = _phrase_match(trend_phrase, product_phrase)
                if match > phrase_score:
                    phrase_score = match
                    phrase_note = (
                        f"trend term '{trend_phrase}' matches product term '{product_phrase}'"
                    )

        # Jaccard over trend vs name/keyword tokens; description-only matches earn
        # partial credit without enlarging the union, so long descriptions don't dilute it.
        core_shared = trend_tokens & core_tokens
        description_shared = trend_tokens & description_tokens
        union = len(trend_tokens | core_tokens)
        token_score = (len(core_shared) + _DESCRIPTION_CREDIT * len(description_shared)) / union

        if phrase_score > 0 and phrase_score >= token_score:
            return phrase_score, phrase_note
        if token_score > 0:
            notes = []
            if core_shared:
                notes.append(f"name/keyword overlap: {', '.join(sorted(core_shared)[:5])}")
            if description_shared:
                notes.append(f"description overlap: {', '.join(sorted(description_shared)[:5])}")
            return token_score, "; ".join(notes)
        return 0.0, "no shared keywords"

    @staticmethod
    def _category_part(
        product: ProductProfile, trend: TrendCandidate, trend_tokens: set[str]
    ) -> tuple[float, str] | None:
        category_tokens = set(_tokens(product.category))
        if not category_tokens:
            return None

        reference = set(_tokens(trend.category))
        label = "trend category"
        if not reference:
            reference, label = trend_tokens, "trend terms"

        shared = category_tokens & reference
        jaccard = len(shared) / len(category_tokens | reference)
        if shared:
            return jaccard, f"product category matches {label}"
        return 0.0, f"product category does not match {label}"

    def _momentum(self, classification: Any) -> _Raw:
        if classification is None:
            return _unavailable("no trend classification available")

        momentum = str(_get(classification, "momentum") or "").strip().lower()
        confidence = str(_get(classification, "confidence") or "").strip().lower()
        settings = self._config.momentum

        if momentum == "insufficient_data":
            return _unavailable("too little data to classify momentum")
        if momentum not in ("emerging", "growing", "stable", "declining"):
            return _unavailable(f"unsupported momentum '{momentum or 'missing'}'")

        multipliers = {
            "high": settings.high_confidence,
            "moderate": settings.moderate_confidence,
            "low": settings.low_confidence,
        }
        if confidence not in multipliers:
            return _unavailable("momentum confidence is unavailable")

        base = getattr(settings, momentum)
        score = _NEUTRAL + (base - _NEUTRAL) * multipliers[confidence]
        return _Raw(_clamp(score), f"{momentum} momentum with {confidence} confidence")

    def _sentiment(self, sentiment: Mapping[str, Any] | None) -> _Raw:
        if sentiment is None:
            return _unavailable("no sentiment analysis available")

        distribution = _get(sentiment, "distribution")
        if not isinstance(distribution, Mapping):
            return _unavailable("sentiment distribution is malformed")

        counts: dict[str, int] = {}
        for label in ("positive", "negative", "neutral", "low_confidence"):
            count = _get(distribution.get(label), "count")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                return _unavailable("sentiment distribution is malformed")
            counts[label] = count

        positive, negative, neutral = counts["positive"], counts["negative"], counts["neutral"]
        confident = positive + negative + neutral
        analyzed = confident + counts["low_confidence"]
        minimum = self._config.min_sentiment_samples
        if confident < minimum:
            return _unavailable(
                f"only {confident} confident reaction(s) of {analyzed} analyzed; need {minimum}"
            )

        # Polarity over confident reactions only: positive=100, neutral=50, negative=0.
        polarity_score = 100.0 * (positive + 0.5 * neutral) / confident
        reliability = confident / analyzed  # Low-confidence share pulls toward neutral.
        score = _NEUTRAL + (polarity_score - _NEUTRAL) * reliability
        return _Raw(
            _clamp(score),
            f"{positive} positive, {negative} negative, {neutral} neutral confident reactions "
            f"({counts['low_confidence']} low-confidence)",
        )

    def _themes(self, product: ProductProfile, analysis: TopicAnalysisResult | None) -> _Raw:
        if analysis is None:
            return _unavailable("no topic analysis available")
        if not _same_workspace(product.workspace_id, analysis.workspace_id):
            raise ValueError("topic analysis belongs to a different workspace than the product")
        if analysis.status not in (TopicStatus.OK, TopicStatus.PARTIAL):
            return _unavailable(f"topic analysis status is '{analysis.status.value}'")

        target = product.product_id.strip().casefold()
        total_docs = linked_docs = themes_used = linked_themes = 0
        total_weight = linked_weight = 0.0
        strongest: tuple[float, str] | None = None

        for item in analysis.themes:
            docs = len(set(item.document_ids))  # Actual evidence, not the declared count.
            if not docs:
                continue
            weight = docs * _clamp(item.theme.confidence, 0.0, 1.0)
            themes_used += 1
            total_docs += docs
            total_weight += weight
            if target in {str(pid).strip().casefold() for pid in item.product_ids}:
                # Only documents attributed to this product count as linked evidence.
                product_docs = min(_product_document_count(item.comparisons, target), docs)
                if product_docs <= 0:
                    continue
                product_weight = product_docs * _clamp(item.theme.confidence, 0.0, 1.0)
                linked_themes += 1
                linked_docs += product_docs
                linked_weight += product_weight
                if strongest is None or product_weight > strongest[0]:
                    strongest = (product_weight, item.theme.name)

        minimum = self._config.min_theme_documents
        if total_docs < minimum or total_weight <= 0:
            return _unavailable(f"only {total_docs} theme evidence document(s); need {minimum}")

        detail = (
            f"{linked_themes} of {themes_used} evidenced themes link to this product "
            f"({linked_docs} of {total_docs} documents)"
        )
        if strongest:
            detail += f"; strongest: '{strongest[1]}'"
        return _Raw(_clamp(100.0 * linked_weight / total_weight), detail)

    # -- public API ---------------------------------------------------------

    def score_trend(
        self,
        product: ProductProfile,
        trend: TrendCandidate,
        *,
        product_embedding: EmbeddingRef | None = None,
    ) -> TrendRelevanceResult:
        """Score one trend for a product (unranked). Raises on workspace mismatch."""
        if not _same_workspace(product.workspace_id, trend.workspace_id):
            raise ValueError("trend belongs to a different workspace than the product")

        raw = {
            RelevanceFactor.SEMANTIC_SIMILARITY: self._semantic(product_embedding, trend.embedding),
            RelevanceFactor.KEYWORD_CATEGORY: self._keyword_category(product, trend),
            RelevanceFactor.TREND_MOMENTUM: self._momentum(trend.classification),
            RelevanceFactor.AUDIENCE_SENTIMENT: self._sentiment(trend.sentiment),
            RelevanceFactor.THEME_ALIGNMENT: self._themes(product, trend.theme_analysis),
        }

        weights = self._config.weights.as_mapping()
        available_weight = sum(weights[f] for f, r in raw.items() if r.score is not None)

        components: list[ComponentScore] = []
        total = 0.0
        for factor in RelevanceFactor:
            result = raw[factor]
            available = result.score is not None and available_weight > 0
            effective = weights[factor] / available_weight * 100.0 if available else 0.0
            contribution = (result.score or 0.0) * effective / 100.0 if available else 0.0
            total += contribution
            components.append(
                ComponentScore(
                    factor=factor,
                    score=round(result.score, 2) if result.score is not None else None,
                    configured_weight=weights[factor],
                    effective_weight=round(effective, 2),
                    contribution=round(contribution, 2),
                    available=available,
                    detail=result.detail,
                )
            )

        scored = available_weight > 0 and available_weight >= self._config.min_weight_coverage
        final = round(_clamp(total), 2) if scored else None
        missing = tuple(c.factor for c in components if not c.available)
        product_label = product.name or product.product_id

        return TrendRelevanceResult(
            trend_id=trend.trend_id.strip(),
            workspace_id=str(UUID(trend.workspace_id)),
            product_id=product.product_id,
            keyword=trend.keyword.strip(),
            rank=None,
            score=final,
            status="ok" if scored else "insufficient_data",
            components=tuple(components),
            missing_factors=missing,
            weight_coverage=round(available_weight, 2),
            explanation=_explain(
                product_label,
                trend.keyword.strip(),
                final,
                components,
                available_weight,
                self._config.min_weight_coverage,
            ),
        )

    def rank_trends(
        self,
        product: ProductProfile,
        trends: Sequence[TrendCandidate],
        *,
        product_embedding: EmbeddingRef | None = None,
    ) -> tuple[TrendRelevanceResult, ...]:
        """Score and rank trends, best first; unscored trends come last without a rank."""
        ids = [trend.trend_id.strip() for trend in trends]
        if len(ids) != len(set(ids)):
            raise ValueError("trend_id values must be unique")

        results = [
            self.score_trend(product, trend, product_embedding=product_embedding)
            for trend in trends
        ]
        results.sort(
            key=lambda r: (r.score is None, -(r.score or 0.0), -r.weight_coverage, r.trend_id)
        )

        ranked: list[TrendRelevanceResult] = []
        position = 0
        for result in results:
            if result.score is None:
                ranked.append(result)
            else:
                position += 1
                ranked.append(replace(result, rank=position))
        return tuple(ranked)


def _explain(
    product_label: str,
    keyword: str,
    score: float | None,
    components: Sequence[ComponentScore],
    coverage: float,
    min_coverage: float,
) -> str:
    available = sorted((c for c in components if c.available), key=lambda c: -c.contribution)
    missing = [c for c in components if not c.available]

    if score is None:
        text = (
            f"No relevance score for trend '{keyword}' and product '{product_label}': "
            f"available factors cover {coverage:.0f}% of the configured weight"
        )
        text += f" (minimum {min_coverage:.0f}%)." if available else "."
    else:
        drivers = "; ".join(
            f"{FACTOR_LABELS[c.factor]} {c.score:.0f}/100 at {c.effective_weight:.1f}% weight "
            f"({c.detail})"
            for c in available
        )
        text = f"Trend '{keyword}' scores {score:.1f}/100 for product '{product_label}'. {drivers}."

    if missing:
        names = "; ".join(f"{FACTOR_LABELS[c.factor]} ({c.detail})" for c in missing)
        text += f" Unavailable and excluded: {names}."
        if available:
            text += " Their weight was redistributed proportionally across the available factors."
    return text
