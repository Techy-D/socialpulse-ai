"""Structured output for the Trend Explanation Agent."""

import math
import re
from collections.abc import Iterator, Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

MAX_SUMMARY_LENGTH = 600
MAX_EXPLANATION_LENGTH = 900
MAX_RISK_REASONS = 10
MAX_RISK_REASON_LENGTH = 300

# Required opening of the summary when the evidence cannot support a conclusion.
INSUFFICIENT_EVIDENCE_NOTICE = "There is not enough evidence for a reliable conclusion."

Summary = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SUMMARY_LENGTH),
]
Explanation = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_EXPLANATION_LENGTH),
]
# Not stripped: risk reasons must be preserved exactly.
RiskReason = Annotated[str, StringConstraints(min_length=1, max_length=MAX_RISK_REASON_LENGTH)]

_TEXT_FIELDS = (
    "summary",
    "momentum_explanation",
    "confidence_explanation",
    "data_quality_explanation",
    "sentiment_explanation",
    "risk_explanation",
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_PERCENTAGE = re.compile(r"(\d+(?:\.\d+)?)[\s-]*(?:%|per\s?cent\b|percentage\b)", re.IGNORECASE)
_THOUSANDS_SEPARATOR = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_RISK_SCORE = re.compile(r"\brisk[\s_-]+scor", re.IGNORECASE)
_SCORE = re.compile(r"\bscor", re.IGNORECASE)
# The only numeric evidence field that is already expressed as a percentage.
_PERCENTAGE_FIELD = "percentage_change"


def is_inconclusive(classification: Mapping[str, Any]) -> bool:
    """True when the classification cannot support a reliable conclusion."""
    return (
        classification["momentum"] == "insufficient_data"
        or classification["confidence"] == "unavailable"
        or classification["quality_status"] in ("failed", "insufficient")
    )


def uses_fallback(classification: Mapping[str, Any]) -> bool:
    return classification["fallback_used"] or classification["quality_status"] == "seeded_fallback"


class TrendExplanation(BaseModel):
    """Plain-language explanation of already-computed trend results."""

    model_config = ConfigDict(extra="forbid", strict=True)

    # Every field is required, so an omitted null or empty list is an error.
    summary: Summary
    momentum_explanation: Explanation
    confidence_explanation: Explanation
    data_quality_explanation: Explanation
    sentiment_explanation: Explanation | None
    risk_explanation: Explanation | None
    risk_level: Literal["low", "medium", "high", "insufficient_data"] | None
    risk_reasons: list[RiskReason] = Field(max_length=MAX_RISK_REASONS)

    def check_against(self, source: Mapping[str, Any]) -> "TrendExplanation":
        """Raise ``ValueError`` if the explanation departs from its source.

        ``source`` is the payload sent to the model: a ``classification``
        mapping and a ``sentiment`` mapping or None.
        """
        classification = source["classification"]
        sentiment = source["sentiment"]

        self._check_labels(classification)
        self._check_sentiment(sentiment)
        self._check_numbers(source)

        return self

    def _check_labels(self, classification: Mapping[str, Any]) -> None:
        if not _mentions(self.momentum_explanation, classification["momentum"]):
            raise ValueError("momentum_explanation does not state the momentum")

        if not _mentions(self.confidence_explanation, classification["confidence"]):
            raise ValueError("confidence_explanation does not state the confidence")

        if is_inconclusive(classification) and not self.summary.startswith(
            INSUFFICIENT_EVIDENCE_NOTICE
        ):
            raise ValueError("summary does not state that evidence is inadequate")

        if uses_fallback(classification) and not _mentions(
            self.data_quality_explanation, "fallback"
        ):
            raise ValueError("data_quality_explanation does not mention fallback data")

    def _check_sentiment(self, sentiment: Mapping[str, Any] | None) -> None:
        if sentiment is None:
            if (
                self.sentiment_explanation is not None
                or self.risk_explanation is not None
                or self.risk_level is not None
                or self.risk_reasons
            ):
                raise ValueError("sentiment or risk output without sentiment input")
            return

        if self.sentiment_explanation is None or self.risk_explanation is None:
            raise ValueError("sentiment and risk explanations are missing")

        if self.risk_level != sentiment["risk"]["level"]:
            raise ValueError("risk_level does not match the source")

        if self.risk_reasons != sentiment["risk"]["reasons"]:
            raise ValueError("risk_reasons do not match the source")

    def _check_numbers(self, source: Mapping[str, Any]) -> None:
        """Reject numbers and percentages that the evidence does not support.

        The internal risk score and sentiment proportions are never evidence.
        Signs are ignored because prose such as "fell by 5" drops them.
        """
        evidence = _quotable_evidence(source)
        numbers = _source_numbers(evidence)
        percentages = _source_percentages(evidence)

        for name in _TEXT_FIELDS:
            text = getattr(self, name) or ""
            forbidden = _SCORE if name == "risk_explanation" else _RISK_SCORE

            if forbidden.search(text):
                raise ValueError(f"{name} refers to an internal score")

            if any(n not in numbers for n in _matches(_NUMBER, text)):
                raise ValueError(f"{name} contains an unsupported number")

            if any(n not in percentages for n in _matches(_PERCENTAGE, text)):
                raise ValueError(f"{name} contains an unsupported percentage")


def _mentions(text: str, label: str) -> bool:
    words = label.replace("_", " ")
    normalized = text.casefold().replace("_", " ")
    return re.search(rf"\b{re.escape(words)}\b", normalized) is not None


def _without_proportions(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _without_proportions(item) for key, item in value.items() if key != "proportion"
        }
    return value


def _quotable_evidence(source: Mapping[str, Any]) -> dict[str, Any]:
    """Copy the source without the values an explanation must not quote."""
    evidence = dict(source)
    sentiment = source["sentiment"]

    if sentiment is not None:
        risk = {k: v for k, v in sentiment["risk"].items() if k != "score"}
        evidence["sentiment"] = {
            **sentiment,
            "distribution": _without_proportions(sentiment["distribution"]),
            "by_source": _without_proportions(sentiment["by_source"]),
            "mixed": _without_proportions(sentiment["mixed"]),
            "risk": risk,
        }

    return evidence


def _finite(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _matches(pattern: re.Pattern[str], text: str) -> Iterator[float]:
    for match in pattern.finditer(_THOUSANDS_SEPARATOR.sub("", text)):
        yield _finite(float(match.group(match.lastindex or 0)))


def _rounded(value: int | float) -> set[float]:
    magnitude = abs(_finite(float(value)))
    # Values below 1, such as proportions, must not turn into 0 or 1.
    digits = (2,) if magnitude < 1 else (0, 1, 2)
    return {magnitude, *(round(magnitude, d) for d in digits)}


def _is_number(value: Any) -> bool:
    # bool is a subclass of int, but it is never a numeric value here.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _source_numbers(value: Any) -> set[float]:
    if _is_number(value):
        return _rounded(value)
    if isinstance(value, str):
        return set(_matches(_NUMBER, value))
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, list):
        return set().union(*(_source_numbers(item) for item in value))
    return set()


def _source_percentages(value: Any, key: str | None = None) -> set[float]:
    """Percentages written in source text, plus ``percentage_change``."""
    if _is_number(value):
        return _rounded(value) if key == _PERCENTAGE_FIELD else set()
    if isinstance(value, str):
        return set(_matches(_PERCENTAGE, value))
    if isinstance(value, Mapping):
        return set().union(*(_source_percentages(v, k) for k, v in value.items()))
    if isinstance(value, list):
        return set().union(*(_source_percentages(item) for item in value))
    return set()
