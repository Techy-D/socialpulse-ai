import pytest
from pydantic import ValidationError

from app.analytics.brand_safety import (
    MAX_RULE_LENGTH,
    MAX_RULES_PER_LIST,
    BrandSafetyField,
    BrandSafetyRules,
    BrandSafetyRuleType,
    MatchMode,
    evaluate_brand_safety,
    evaluate_brand_safety_batch,
)
from app.analytics.product_relevance import TrendCandidate

WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
OTHER_WORKSPACE_ID = "22222222-2222-2222-2222-222222222222"


def make_trend(keyword="running", trend_id="t1", **overrides):
    return TrendCandidate(
        trend_id=trend_id, workspace_id=WORKSPACE_ID, keyword=keyword, **overrides
    )


def is_excluded(keyword, rule, **options):
    rules = BrandSafetyRules(blocked_keywords=(rule,), **options)
    return evaluate_brand_safety(make_trend(keyword), rules).is_excluded


@pytest.mark.parametrize(
    ("mode", "keyword", "expected"),
    [
        (MatchMode.EXACT, "cat", True),
        (MatchMode.EXACT, "cat food", False),
        (MatchMode.SUBSTRING, "concatenate", True),
        (MatchMode.SUBSTRING, "dog", False),
        (MatchMode.WHOLE_WORD, "cat food", True),
        (MatchMode.WHOLE_WORD, "my cat!", True),
        (MatchMode.WHOLE_WORD, "cat-nap", True),
        (MatchMode.WHOLE_WORD, "concat the cat", True),
        (MatchMode.WHOLE_WORD, "concatenate", False),
        (MatchMode.WHOLE_WORD, "cat_food", False),
        (MatchMode.WHOLE_WORD, "cat2", False),
    ],
)
def test_match_modes(mode, keyword, expected):
    assert is_excluded(keyword, "cat", match_mode=mode) is expected


def test_default_is_case_insensitive_whole_word():
    rules = BrandSafetyRules()

    assert rules.match_mode is MatchMode.WHOLE_WORD
    assert rules.case_sensitive is False


@pytest.mark.parametrize(
    ("keyword", "rule", "case_sensitive", "expected"),
    [
        ("CASINO", "casino", False, True),
        ("casino", "Casino", True, False),
        ("Casino", "Casino", True, True),
        ("STRASSE", "Straße", False, True),
    ],
)
def test_case_sensitivity(keyword, rule, case_sensitive, expected):
    assert is_excluded(keyword, rule, case_sensitive=case_sensitive) is expected


@pytest.mark.parametrize(
    ("keyword", "rule"),
    [
        ("ＣＡＳＩＮＯ night", "casino"),
        ("cafe\u0301 culture", "café"),
        ("online \u00a0  gambling", "online gambling"),
    ],
)
def test_unicode_and_whitespace_are_normalized(keyword, rule):
    assert is_excluded(keyword, rule)


def test_combining_marks_do_not_create_word_boundaries():
    assert not is_excluded("करी", "कर")
    assert is_excluded("कर नियम", "कर")


@pytest.mark.parametrize(
    ("field", "rule_type", "trend", "matched_field"),
    [
        (
            "blocked_keywords",
            BrandSafetyRuleType.BLOCKED_KEYWORD,
            make_trend("casino night"),
            BrandSafetyField.KEYWORD,
        ),
        (
            "restricted_topics",
            BrandSafetyRuleType.RESTRICTED_TOPIC,
            make_trend(related_terms=("casino",)),
            BrandSafetyField.RELATED_TERMS,
        ),
        (
            "blocked_categories",
            BrandSafetyRuleType.BLOCKED_CATEGORY,
            make_trend(category="Casino"),
            BrandSafetyField.CATEGORY,
        ),
    ],
)
def test_rule_types_report_what_matched(field, rule_type, trend, matched_field):
    result = evaluate_brand_safety(trend, BrandSafetyRules(**{field: ("casino",)}))

    assert result.is_excluded
    assert result.rule_type is rule_type
    assert result.rule_value == "casino"
    assert result.matched_field is matched_field
    assert "casino" in result.reason.casefold()


def test_category_and_term_rules_do_not_cross_fields():
    categories = BrandSafetyRules(blocked_categories=("casino",))
    keywords = BrandSafetyRules(blocked_keywords=("casino",))

    assert not evaluate_brand_safety(make_trend("casino"), categories).is_excluded
    assert not evaluate_brand_safety(make_trend(category="casino"), keywords).is_excluded


def test_keyword_match_takes_precedence():
    rules = BrandSafetyRules(
        blocked_keywords=("casino",),
        restricted_topics=("casino",),
        blocked_categories=("gaming",),
    )
    trend = make_trend("casino", related_terms=("casino",), category="gaming")

    result = evaluate_brand_safety(trend, rules)

    assert result.matched_field is BrandSafetyField.KEYWORD
    assert result.rule_type is BrandSafetyRuleType.BLOCKED_KEYWORD


def test_any_of_multiple_rules_excludes():
    rules = BrandSafetyRules(blocked_keywords=("alcohol", "casino"))

    assert evaluate_brand_safety(make_trend("casino"), rules).rule_value == "casino"


def test_rules_are_cleaned_and_deduplicated():
    rules = BrandSafetyRules(blocked_keywords=("  casino ", "casino", "online   betting", "Casino"))

    assert rules.blocked_keywords == ("casino", "online betting", "Casino")


@pytest.mark.parametrize(
    "values",
    [
        {"blocked_keywords": ("  ",)},
        {"blocked_categories": ("",)},
        {"restricted_topics": ("x" * (MAX_RULE_LENGTH + 1),)},
        {"blocked_keywords": ("x",) * (MAX_RULES_PER_LIST + 1)},
        {"blocked_keywords": (123,)},
        {"case_sensitive": "yes"},
        {"match_mode": "regex"},
        {"unknown_field": True},
    ],
)
def test_invalid_rules_are_rejected(values):
    with pytest.raises(ValidationError):
        BrandSafetyRules(**values)


def test_safe_trend_remains_eligible():
    result = evaluate_brand_safety(make_trend(), BrandSafetyRules(blocked_keywords=("casino",)))

    assert not result.is_excluded
    assert result.rule_type is None
    assert result.rule_value is None
    assert result.matched_field is None
    assert result.matched_value is None


def test_empty_rules_exclude_nothing():
    assert not evaluate_brand_safety(make_trend("casino"), BrandSafetyRules()).is_excluded


def test_batch_keeps_input_order_and_flags_only_matches():
    trends = [
        make_trend("running", "a"),
        make_trend("casino", "b"),
        make_trend("hiking", "c"),
    ]

    results = evaluate_brand_safety_batch(trends, BrandSafetyRules(blocked_keywords=("casino",)))

    assert [r.trend_id for r in results] == ["a", "b", "c"]
    assert [r.is_excluded for r in results] == [False, True, False]


def test_empty_batch():
    assert evaluate_brand_safety_batch([], BrandSafetyRules()) == ()


def test_matching_workspace_rules_are_applied():
    rules = BrandSafetyRules(workspace_id=WORKSPACE_ID, blocked_keywords=("casino",))

    assert evaluate_brand_safety(make_trend("casino"), rules).is_excluded


@pytest.mark.parametrize("batch", [False, True])
def test_other_workspace_rules_are_rejected(batch):
    rules = BrandSafetyRules(workspace_id=OTHER_WORKSPACE_ID)

    with pytest.raises(ValueError, match="workspace"):
        if batch:
            evaluate_brand_safety_batch([make_trend()], rules)
        else:
            evaluate_brand_safety(make_trend(), rules)


def test_rules_must_be_the_rules_model():
    with pytest.raises(TypeError):
        evaluate_brand_safety(make_trend(), {"blocked_keywords": ["casino"]})
