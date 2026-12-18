"""Brand-safety hard exclusion for trend candidates.

Pure and I/O-free. Brand safety is a gate, never a weighted relevance factor:
callers evaluate candidates first and rank only the ones that are not excluded.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

from app.analytics.product_relevance import TrendCandidate

MAX_RULES_PER_LIST = 1000
MAX_RULE_LENGTH = 200


class MatchMode(StrEnum):
    EXACT = "exact"  # Whole value equals the rule.
    SUBSTRING = "substring"  # Rule occurs anywhere in the value.
    WHOLE_WORD = "whole_word"  # Rule occurs bounded by non-word characters.


class BrandSafetyRuleType(StrEnum):
    BLOCKED_KEYWORD = "blocked_keyword"
    BLOCKED_CATEGORY = "blocked_category"
    RESTRICTED_TOPIC = "restricted_topic"


class BrandSafetyField(StrEnum):
    KEYWORD = "keyword"
    RELATED_TERMS = "related_terms"
    CATEGORY = "category"


_RULE_LABELS = {
    BrandSafetyRuleType.BLOCKED_KEYWORD: "blocked keyword",
    BrandSafetyRuleType.BLOCKED_CATEGORY: "blocked category",
    BrandSafetyRuleType.RESTRICTED_TOPIC: "restricted topic",
}
_FIELD_LABELS = {
    BrandSafetyField.KEYWORD: "keyword",
    BrandSafetyField.RELATED_TERMS: "related term",
    BrandSafetyField.CATEGORY: "category",
}
_MODE_LABELS = {
    MatchMode.EXACT: "exact",
    MatchMode.SUBSTRING: "substring",
    MatchMode.WHOLE_WORD: "whole-word",
}


class BrandSafetyRules(BaseModel):
    """Validated brand-safety rules for one workspace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: UUID | None = None  # When set, only this workspace's trends are evaluated.
    blocked_keywords: tuple[StrictStr, ...] = Field(default=(), max_length=MAX_RULES_PER_LIST)
    blocked_categories: tuple[StrictStr, ...] = Field(default=(), max_length=MAX_RULES_PER_LIST)
    restricted_topics: tuple[StrictStr, ...] = Field(default=(), max_length=MAX_RULES_PER_LIST)
    case_sensitive: StrictBool = False
    match_mode: MatchMode = MatchMode.WHOLE_WORD

    @field_validator("blocked_keywords", "blocked_categories", "restricted_topics")
    @classmethod
    def _clean_rules(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for value in values:
            rule = " ".join(value.split())
            if not rule:
                raise ValueError("rules must not be blank")
            if len(rule) > MAX_RULE_LENGTH:
                raise ValueError(f"rules must be at most {MAX_RULE_LENGTH} characters")
            cleaned.append(rule)
        return tuple(dict.fromkeys(cleaned))  # Drop exact duplicates, keep order.


@dataclass(frozen=True, slots=True)
class BrandSafetyResult:
    trend_id: str
    workspace_id: str
    is_excluded: bool
    rule_type: BrandSafetyRuleType | None
    rule_value: str | None
    matched_field: BrandSafetyField | None
    matched_value: str | None  # The candidate text that matched.
    match_mode: MatchMode
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------


def _normalize(value: str, case_sensitive: bool) -> str:
    text = " ".join(unicodedata.normalize("NFKC", value).split())
    return text if case_sensitive else text.casefold()


def _is_word_char(char: str) -> bool:
    """Letters, combining marks, numbers and connector punctuation such as '_'."""
    category = unicodedata.category(char)
    return category[0] in "LMN" or category == "Pc"


def _matches(text: str, rule: str, mode: MatchMode) -> bool:
    if mode is MatchMode.EXACT:
        return text == rule
    if mode is MatchMode.SUBSTRING:
        return rule in text

    start = 0
    while (index := text.find(rule, start)) != -1:
        end = index + len(rule)
        if (index == 0 or not _is_word_char(text[index - 1])) and (
            end == len(text) or not _is_word_char(text[end])
        ):
            return True
        start = index + 1
    return False


# Each entry: (rule type, original rule, normalized rule).
_RuleSet = tuple[tuple[BrandSafetyRuleType, str, str], ...]


@dataclass(frozen=True, slots=True)
class _CompiledRules:
    rules: BrandSafetyRules
    term_rules: _RuleSet
    category_rules: _RuleSet


def _compile(rules: BrandSafetyRules) -> _CompiledRules:
    if not isinstance(rules, BrandSafetyRules):
        raise TypeError("rules must be a BrandSafetyRules instance")

    def build(rule_type: BrandSafetyRuleType, values: Sequence[str]) -> _RuleSet:
        return tuple((rule_type, v, _normalize(v, rules.case_sensitive)) for v in values)

    return _CompiledRules(
        rules=rules,
        term_rules=(
            *build(BrandSafetyRuleType.BLOCKED_KEYWORD, rules.blocked_keywords),
            *build(BrandSafetyRuleType.RESTRICTED_TOPIC, rules.restricted_topics),
        ),
        category_rules=build(BrandSafetyRuleType.BLOCKED_CATEGORY, rules.blocked_categories),
    )


def _evaluate(candidate: TrendCandidate, compiled: _CompiledRules) -> BrandSafetyResult:
    rules = compiled.rules
    workspace = UUID(str(candidate.workspace_id))
    if rules.workspace_id is not None and rules.workspace_id != workspace:
        raise ValueError("brand-safety rules belong to a different workspace than the trend")

    # Evaluation order: keyword, related terms, category. First match wins.
    checks: list[tuple[BrandSafetyField, str | None, _RuleSet]]
    checks = [(BrandSafetyField.KEYWORD, candidate.keyword, compiled.term_rules)]
    checks.extend(
        (BrandSafetyField.RELATED_TERMS, term, compiled.term_rules)
        for term in candidate.related_terms or ()
    )
    checks.append((BrandSafetyField.CATEGORY, candidate.category, compiled.category_rules))

    for field, value, candidates in checks:
        if not isinstance(value, str) or not value.strip() or not candidates:
            continue
        text = _normalize(value, rules.case_sensitive)
        for rule_type, original, normalized in candidates:
            if _matches(text, normalized, rules.match_mode):
                clean_value = " ".join(value.split())
                return BrandSafetyResult(
                    trend_id=candidate.trend_id.strip(),
                    workspace_id=str(workspace),
                    is_excluded=True,
                    rule_type=rule_type,
                    rule_value=original,
                    matched_field=field,
                    matched_value=clean_value,
                    match_mode=rules.match_mode,
                    reason=(
                        f"Excluded by brand safety: trend {_FIELD_LABELS[field]} "
                        f"'{clean_value}' matched {_RULE_LABELS[rule_type]} '{original}' "
                        f"({_MODE_LABELS[rules.match_mode]} match)."
                    ),
                )

    return BrandSafetyResult(
        trend_id=candidate.trend_id.strip(),
        workspace_id=str(workspace),
        is_excluded=False,
        rule_type=None,
        rule_value=None,
        matched_field=None,
        matched_value=None,
        match_mode=rules.match_mode,
        reason="No brand-safety rules matched this trend.",
    )


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def evaluate_brand_safety(candidate: TrendCandidate, rules: BrandSafetyRules) -> BrandSafetyResult:
    """Evaluate one trend against workspace rules.

    Empty rules exclude nothing; missing category or related terms are skipped.
    Raises ValueError if the rules and trend belong to different workspaces.
    """
    return _evaluate(candidate, _compile(rules))


def evaluate_brand_safety_batch(
    candidates: Sequence[TrendCandidate], rules: BrandSafetyRules
) -> tuple[BrandSafetyResult, ...]:
    """Evaluate trends in input order, compiling the rules once."""
    compiled = _compile(rules)
    return tuple(_evaluate(candidate, compiled) for candidate in candidates)
