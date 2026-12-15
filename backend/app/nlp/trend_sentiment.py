"""Trend-level sentiment aggregation and explainable risk flags."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict

from app.nlp.model_registry import get_model_config
from app.nlp.text_utils import normalize_text

if TYPE_CHECKING:
    from app.nlp.inference import SentimentInferenceEngine

logger = logging.getLogger(__name__)

_SENTIMENTS = ("negative", "neutral", "positive")
# Per-item buckets; they partition the analyzed items and sum to 1.
DISTRIBUTION_LABELS = ("positive", "negative", "neutral", "low_confidence")

DEFAULT_MIN_CONFIDENCE = 0.55
MIN_SAMPLE_SIZE = 5  # Below this, no risk level is assigned.
POLARIZATION_SHARE = 0.25  # Each side's share of confident reactions for "mixed".
NEGATIVE_DOMINANCE_SHARE = 0.5
BACKLASH_COMMENT_NEGATIVE_SHARE = 0.5
BACKLASH_POST_NEGATIVE_MAX = 0.25
BACKLASH_MIN_GROUP_SIZE = 3
LOW_CONFIDENCE_WARN_SHARE = 0.4
LOW_CONFIDENCE_CAP_SHARE = 0.5


class LabelShare(TypedDict):
    count: int
    proportion: float


class MixedReaction(TypedDict):
    """Trend-level divide: both positive and negative reactions are substantial.

    ``count``/``proportion`` cover the positive and negative reactions that make
    up the divide (0 when not mixed); the proportion is over analyzed items.
    """

    is_mixed: bool
    count: int
    proportion: float


class RiskFlag(TypedDict):
    """Risk level with the signals that produced it."""

    level: str  # "low" | "medium" | "high" | "insufficient_data"
    score: int
    reasons: list[str]


class TrendSentimentResult(TypedDict):
    keyword: str
    total_items: int
    analyzed_count: int
    skipped: dict[str, int]
    reused_seeded_count: int
    inferred_count: int
    distribution: dict[str, LabelShare]
    mixed: MixedReaction
    by_source: dict[str, dict[str, LabelShare]]
    risk: RiskFlag


@dataclass
class _Item:
    source: str  # "post" | "comment"
    text: str | None
    language: str | None
    seeded: tuple[str, float] | None


def _get(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return normalize_text(value) or None


def _first_text(item: Any, fields: tuple[str, ...]) -> str | None:
    for field in fields:
        text = _clean_text(_get(item, field))
        if text:
            return text
    return None


def _validated_prediction(label: Any, score: Any) -> tuple[str, float] | None:
    """Return a normalized (label, score) pair, or None if either is invalid."""
    if (
        isinstance(label, str)
        and label.strip().lower() in _SENTIMENTS
        and isinstance(score, (int, float))
        and not isinstance(score, bool)
        and math.isfinite(score)
        and 0.0 <= score <= 1.0
    ):
        return label.strip().lower(), float(score)
    return None


def _seeded_sentiment(item: Any) -> tuple[Mapping | None, tuple[str, float] | None]:
    """Return the seeded sentiment container and its prediction if valid."""
    nested = _get(item, "sentiment")
    container = nested if isinstance(nested, Mapping) else item
    return container, _validated_prediction(
        _get(container, "sentiment_label"), _get(container, "sentiment_score")
    )


def _supported_language(value: Any) -> str | None | bool:
    """Return a supported code, None if absent, or False if unsupported."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return get_model_config(value).language
    except (TypeError, ValueError):
        return False


def _declared_language(raw: Any) -> str | None:
    """Supported language declared on the item itself, regardless of its text."""
    container, _ = _seeded_sentiment(raw)
    for value in (
        _supported_language(_get(raw, "language")),
        _supported_language(_get(container, "language")),
    ):
        if value is False:  # Unsupported: do not pass it on to comments.
            return None
        if value:
            return value
    return None


def _build_item(
    raw: Any, source: str, fallback_language: str | None
) -> tuple[_Item | None, str | None]:
    """Normalize one post/comment; return (item, skip_reason)."""
    if source == "post":
        text = _first_text(raw, ("content", "title"))
    else:
        text = _first_text(raw, ("text", "content"))

    container, seeded = _seeded_sentiment(raw)
    explicit = _supported_language(_get(raw, "language"))
    seeded_lang = _supported_language(_get(container, "language"))

    # Explicit per-item language wins, then the seeded one, then the parent's.
    for candidate in (explicit, seeded_lang):
        if candidate is False:
            return None, "unsupported_language"
    language = explicit or seeded_lang or fallback_language

    # A seeded prediction from a different language's model is not reusable.
    if seeded and explicit and seeded_lang and explicit != seeded_lang:
        seeded = None

    if not text:  # Seeded predictions without usable text are not counted either.
        return None, "missing_text"
    if seeded:
        return _Item(source, text, language, seeded), None
    if not language:
        return None, "missing_language"
    return _Item(source, text, language, None), None


def _shares(counts: Counter, total: int) -> dict[str, LabelShare]:
    """Counts and 4-dp proportions that sum to exactly 1.0 (0.0 if empty)."""
    units = {label: 0 for label in DISTRIBUTION_LABELS}
    if total:
        raw = {label: counts[label] * 10000 / total for label in DISTRIBUTION_LABELS}
        units = {label: int(value) for label, value in raw.items()}
        leftover = 10000 - sum(units.values())
        for label in sorted(raw, key=lambda k: raw[k] - units[k], reverse=True)[:leftover]:
            units[label] += 1
    return {
        label: {"count": counts[label], "proportion": units[label] / 10000}
        for label in DISTRIBUTION_LABELS
    }


def _confident(counts: Counter) -> int:
    return sum(counts[label] for label in _SENTIMENTS)


def _mixed_reaction(overall: Counter, analyzed: int) -> MixedReaction:
    """Mixed only when positive and negative each hold a real share of confident reactions."""
    confident = _confident(overall)
    is_mixed = bool(confident) and (
        overall["positive"] / confident >= POLARIZATION_SHARE
        and overall["negative"] / confident >= POLARIZATION_SHARE
    )
    count = overall["positive"] + overall["negative"] if is_mixed else 0
    return {
        "is_mixed": is_mixed,
        "count": count,
        "proportion": round(count / analyzed, 4) if analyzed else 0.0,
    }


def _assess_risk(
    overall: Counter,
    posts: Counter,
    comments: Counter,
    mixed: MixedReaction,
    scores: Mapping[str, list[float]],
) -> RiskFlag:
    total = sum(overall.values())
    confident = _confident(overall)
    if confident < MIN_SAMPLE_SIZE:
        return {
            "level": "insufficient_data",
            "score": 0,
            "reasons": [
                (
                    f"Only {confident} confident prediction(s) out of {total} analyzed; "
                    f"need {MIN_SAMPLE_SIZE}."
                )
            ],
        }

    # Shares below are over confident reactions; low-confidence ones are excluded.
    pos = overall["positive"] / confident
    neg = overall["negative"] / confident
    low = overall["low_confidence"] / total
    reasons: list[str] = []
    score = 0

    if mixed["is_mixed"]:
        score += 2
        reasons.append(f"Divided: {pos:.0%} positive vs {neg:.0%} negative reactions.")

    post_conf, comment_conf = _confident(posts), _confident(comments)
    if post_conf >= BACKLASH_MIN_GROUP_SIZE and comment_conf >= BACKLASH_MIN_GROUP_SIZE:
        post_neg = posts["negative"] / post_conf
        comment_neg = comments["negative"] / comment_conf
        if (
            comment_neg >= BACKLASH_COMMENT_NEGATIVE_SHARE
            and post_neg <= BACKLASH_POST_NEGATIVE_MAX
        ):
            score += 2
            reasons.append(
                f"Backlash pattern: {comment_neg:.0%} of comments negative "
                f"vs {post_neg:.0%} of posts."
            )

    if neg >= NEGATIVE_DOMINANCE_SHARE:
        # Weak on its own: one-sided negativity is not controversy.
        score += 1
        neg_scores = scores["negative"]
        avg = sum(neg_scores) / len(neg_scores) if neg_scores else 0.0
        reasons.append(
            f"Negative-dominant ({neg:.0%}, avg confidence {avg:.2f}); "
            "not risky without division or backlash."
        )

    level = "high" if score >= 3 else "medium" if score >= 2 else "low"

    if low >= LOW_CONFIDENCE_WARN_SHARE:
        reasons.append(f"{low:.0%} of predictions are low-confidence.")
    if low >= LOW_CONFIDENCE_CAP_SHARE and level == "high":
        level = "medium"
        reasons.append("Level capped at medium due to low prediction confidence.")

    if not reasons:
        reasons.append("No division, backlash, or dominant negativity detected.")
    return {"level": level, "score": score, "reasons": reasons}


def analyze_trend_sentiment(
    keyword: str,
    posts: Sequence[Mapping[str, Any]] | None = None,
    comments: Sequence[Mapping[str, Any]] | None = None,
    *,
    engine: SentimentInferenceEngine | None = None,
    default_language: str | None = None,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> TrendSentimentResult:
    """Aggregate sentiment for a trend's posts and comments and flag risk.

    Posts use ``content`` (fallback ``title``); comments use ``text`` (fallback
    ``content``). Language comes from the item's ``language``, then its seeded
    sentiment language, then (for comments) the parent post matched by
    ``post_id``, then ``default_language``. Valid seeded predictions are reused;
    everything else goes through the shared inference engine, one call per
    language. Predictions below ``min_confidence`` are bucketed as
    ``low_confidence``; ``mixed`` is a separate trend-level flag for divided
    positive/negative feedback. Items with no usable text/language, an
    unsupported language, a failed inference, or an invalid prediction are
    skipped and counted, never raised.
    """
    if not isinstance(keyword, str) or not keyword.strip():
        raise ValueError("keyword must be a non-empty string")
    if not 0.0 <= min_confidence <= 1.0:
        raise ValueError("min_confidence must be between 0 and 1")
    default = _supported_language(default_language)
    if default is False:
        raise ValueError("default_language must be one of: en, hi, mr")

    posts = list(posts or [])
    comments = list(comments or [])
    skipped: Counter[str] = Counter()
    items: list[_Item] = []
    post_languages: dict[str, str] = {}

    for raw in posts:
        item, reason = _build_item(raw, "post", default)
        post_id = _get(raw, "id")
        declared = _declared_language(raw)
        if declared and post_id is not None:
            post_languages[str(post_id)] = declared
        if item:
            items.append(item)
        else:
            skipped[reason] += 1

    for raw in comments:
        parent = _get(raw, "post_id")
        fallback = post_languages.get(str(parent)) if parent is not None else None
        item, reason = _build_item(raw, "comment", fallback or default)
        if item:
            items.append(item)
        else:
            skipped[reason] += 1

    predictions: list[tuple[_Item, str, float]] = []
    pending: dict[str, list[_Item]] = {}
    for item in items:
        if item.seeded:
            predictions.append((item, *item.seeded))
        else:
            pending.setdefault(item.language, []).append(item)
    reused = len(predictions)

    for language, group in pending.items():
        try:
            if engine is None:
                from app.nlp.inference import SentimentInferenceEngine

                engine = SentimentInferenceEngine()
            results = engine.predict([item.text for item in group], language)
            if len(results) != len(group):
                raise ValueError("prediction count mismatch")
            for item, result in zip(group, results):
                valid = _validated_prediction(
                    _get(result, "sentiment_label"), _get(result, "sentiment_score")
                )
                if valid is None:
                    skipped["invalid_prediction"] += 1
                else:
                    predictions.append((item, *valid))
        except Exception as exc:  # noqa: BLE001 - one language must not sink the rest
            logger.warning(
                "Sentiment inference failed for %r (%s): %s",
                keyword,
                language,
                type(exc).__name__,
            )
            skipped["inference_failed"] += len(group)

    overall: Counter[str] = Counter()
    by_source = {"post": Counter(), "comment": Counter()}
    scores: dict[str, list[float]] = {label: [] for label in _SENTIMENTS}
    for item, label, score in predictions:
        bucket = label if score >= min_confidence else "low_confidence"
        overall[bucket] += 1
        by_source[item.source][bucket] += 1
        if bucket != "low_confidence":
            scores[label].append(score)

    analyzed = len(predictions)  # Validated predictions only.
    mixed = _mixed_reaction(overall, analyzed)
    return {
        "keyword": keyword.strip(),
        "total_items": len(posts) + len(comments),
        "analyzed_count": analyzed,
        "skipped": dict(skipped),
        "reused_seeded_count": reused,
        "inferred_count": analyzed - reused,
        "distribution": _shares(overall, analyzed),
        "mixed": mixed,
        "by_source": {
            source: _shares(counts, sum(counts.values())) for source, counts in by_source.items()
        },
        "risk": _assess_risk(overall, by_source["post"], by_source["comment"], mixed, scores),
    }
