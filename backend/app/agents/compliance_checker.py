"""Deterministic, workspace-scoped checks for generated platform drafts."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from app.nlp.topic_embeddings import EmbeddingBatch, EmbeddingError, EmbeddingProvider

DUPLICATE_THRESHOLD = 0.90
PLATFORM_LIMITS: dict[str, dict[str, int]] = {
    "youtube": {"title": 100, "description": 5000},
    "instagram": {},
    "linkedin": {},
}
_FACTUAL = re.compile(
    r"\b(?:guarantee(?:s|d)?|clinically proven|certified|\d+(?:\.\d+)?\s*%|"
    r"cures?|treats?|prevents?|lasts?\s+\d+)\b", re.IGNORECASE
)


@dataclass(frozen=True, slots=True)
class Violation:
    code: str
    severity: str
    platform: str
    field: str
    reason: str
    matched_phrase: str | None = None
    compared_draft_id: str | None = None
    similarity: float | None = None


@dataclass(frozen=True, slots=True)
class ComplianceResult:
    passed: bool
    violations: tuple[Violation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "violations": [asdict(v) for v in self.violations]}


def _fields(platform: str, draft: Mapping[str, Any]) -> dict[str, str]:
    if platform == "instagram":
        return {"caption": draft.get("caption", ""), "call_to_action": draft.get("call_to_action", ""), "hashtags": " ".join(draft.get("hashtags", []))}
    if platform == "youtube":
        return {"title": draft.get("title", ""), "script": draft.get("script", ""), "description": draft.get("description", "")}
    if platform == "linkedin":
        return {"post": draft.get("post", ""), "call_to_action": draft.get("call_to_action", ""), "hashtags": " ".join(draft.get("hashtags", []))}
    raise ValueError("Unsupported platform.")


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        raise ValueError("Embedding vectors must have equal nonzero dimensions.")
    denominator = math.sqrt(sum(v * v for v in left) * sum(v * v for v in right))
    return sum(a * b for a, b in zip(left, right, strict=True)) / denominator if denominator else 0.0


async def check_draft(
    *, workspace_id: str, platform: str, draft: Mapping[str, Any],
    forbidden_claims: Sequence[str] = (),
    comparison_drafts: Sequence[Mapping[str, Any]] = (),
    embedding_provider: EmbeddingProvider | None = None,
    threshold: float = DUPLICATE_THRESHOLD,
    limits: Mapping[str, Mapping[str, int]] | None = None,
) -> ComplianceResult:
    """Check one draft against supplied same-workspace/platform references.

    Comparison rows must explicitly carry workspace_id and platform. Facts are
    not invented: concrete factual claims without supplied evidence require review.
    """
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be between zero and one.")
    fields = _fields(platform, draft)
    violations: list[Violation] = []
    rules = tuple(c for c in forbidden_claims if isinstance(c, str) and c.strip())
    for field, text in fields.items():
        for phrase in rules:
            if phrase.casefold() in text.casefold():
                violations.append(Violation("forbidden_topic", "blocking", platform, field,
                    f"The {field} contains workspace-forbidden phrase '{phrase}'.", phrase))
        for match in _FACTUAL.finditer(text):
            violations.append(Violation("unsupported_claim", "review_required", platform, field,
                f"The factual claim near '{match.group(0)}' needs substantiation; no evidence was supplied."))

    configured = (limits or PLATFORM_LIMITS).get(platform, {})
    for field, maximum in configured.items():
        if field in fields and isinstance(maximum, int) and len(fields[field]) > maximum:
            violations.append(Violation("platform_limit", "blocking", platform, field,
                f"{field} is {len(fields[field])} characters; configured maximum is {maximum}."))

    refs = [r for r in comparison_drafts if r.get("workspace_id") == workspace_id and r.get("platform") == platform and r.get("id") != draft.get("id")]
    if refs:
        if embedding_provider is None:
            violations.append(Violation("duplicate_check_unavailable", "review_required", platform, next(iter(fields)),
                "Same-platform comparison drafts exist, but no embedding provider is available."))
        else:
            current_text = " ".join(fields.values())
            valid_refs = [(r, " ".join(_fields(platform, r.get("content", r)).values())) for r in refs]
            texts = [current_text, *(text for _, text in valid_refs)]
            try:
                batch = await embedding_provider.embed(texts)
            except (EmbeddingError, ValueError, TypeError) as exc:
                violations.append(Violation("duplicate_check_unavailable", "review_required", platform, next(iter(fields)),
                    f"Duplicate comparison could not run ({type(exc).__name__}); human review is required."))
                batch = None
            if batch is None:
                return ComplianceResult(True, tuple(violations))
            if not isinstance(batch, EmbeddingBatch):
                violations.append(Violation("duplicate_check_unavailable", "review_required", platform, next(iter(fields)),
                    "Embedding provider returned an invalid response; human review is required."))
                return ComplianceResult(True, tuple(violations))
            if len(batch.vectors) != len(texts):
                violations.append(Violation("duplicate_check_unavailable", "review_required", platform, next(iter(fields)),
                    "Embedding provider returned an incomplete result; human review is required."))
                return ComplianceResult(True, tuple(violations))
            if any(not vector or any(not math.isfinite(value) for value in vector) for vector in batch.vectors) or len({len(vector) for vector in batch.vectors}) != 1:
                violations.append(Violation("duplicate_check_unavailable", "review_required", platform, next(iter(fields)),
                    "Embedding provider returned a missing vector; human review is required."))
                return ComplianceResult(True, tuple(violations))
            for (ref, _), vector in zip(valid_refs, batch.vectors[1:], strict=True):
                score = _cosine(batch.vectors[0], vector)
                if score >= threshold:
                    violations.append(Violation("duplicate", "blocking", platform, next(iter(fields)),
                        f"Draft similarity {score:.3f} meets the configured duplicate threshold {threshold:.2f}.", compared_draft_id=str(ref.get("id", "")), similarity=score))
    return ComplianceResult(not any(v.severity == "blocking" for v in violations), tuple(violations))
