
"""Historical performance for products and topics inferred from post content."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from statistics import mean, median
from typing import Any

from app.analytics.posting_time_analysis import select_latest_snapshot

METRIC_NAMES = (
    "views",
    "reach",
    "impressions",
    "likes",
    "comments",
    "shares",
)

# Avoid matching common filler words from product descriptions.
_STOP_WORDS = {
    "a", "an", "and", "for", "in", "of", "our", "the", "to", "with",
}


def _normalise_terms(values: Iterable[Any]) -> set[str]:
    terms: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        for word in value.casefold().replace("-", " ").split():
            cleaned = "".join(char for char in word if char.isalnum())
            if len(cleaned) > 1 and cleaned not in _STOP_WORDS:
                terms.add(cleaned)
    return terms


def product_matches_post(product: Mapping[str, Any], content: Any) -> bool:
    """Match a product when one of its meaningful terms occurs in post text."""
    if not isinstance(content, str) or not content.strip():
        return False

    values = [
        product.get("name"),
        product.get("description"),
        *(product.get("keywords") or []),
    ]
    terms = _normalise_terms(values)
    post_terms = _normalise_terms([content])
    return bool(terms.intersection(post_terms))


def topic_matches_post(topic: str, content: Any) -> bool:
    """Match a topic as a whole phrase or as a meaningful individual term."""
    if not isinstance(content, str):
        return False

    phrase = " ".join(topic.casefold().split())
    text = " ".join(content.casefold().split())
    if phrase and phrase in text:
        return True

    topic_terms = _normalise_terms([topic])
    post_terms = _normalise_terms([content])
    return bool(topic_terms.intersection(post_terms))


def build_performance_result(
    *,
    subject_type: str,
    subject: str,
    subject_id: str | None,
    posts: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Aggregate latest valid metric snapshots for matched published posts."""
    metric_values: dict[str, list[float]] = {
        name: [] for name in METRIC_NAMES
    }
    sample_size = 0

    for post in posts:
        if str(post.get("status", "")).casefold() != "published":
            continue

        snapshots = post.get("post_metrics") or []
        if isinstance(snapshots, Mapping):
            snapshots = [snapshots]

        snapshot = select_latest_snapshot(snapshots)
        if snapshot is None:
            continue

        sample_size += 1
        for name in METRIC_NAMES:
            value = getattr(snapshot, name)
            if value is not None:
                metric_values[name].append(value)

    metrics = {}
    for name, values in metric_values.items():
        if values:
            metrics[name] = {
                "mean": mean(values),
                "median": median(values),
                "total": sum(values),
            }
        else:
            metrics[name] = {
                "mean": None,
                "median": None,
                "total": None,
            }

    return {
        "subject_type": subject_type,
        "subject_id": subject_id,
        "subject": subject,
        "sample_size": sample_size,
        "status": "ok" if sample_size else "insufficient_data",
        "metrics": metrics,
        "attribution_method": "content_keyword_match",
    }
