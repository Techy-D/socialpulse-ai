"""Tests for the Trend Explanation Agent. No LLM or network calls are made."""

import copy
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum

import pytest
from pydantic import ValidationError

from app.llm.agents import trend_explanation_agent as agent
from app.llm.schemas.trend_explanation import (
    INSUFFICIENT_EVIDENCE_NOTICE,
    MAX_EXPLANATION_LENGTH,
    MAX_RISK_REASON_LENGTH,
    MAX_RISK_REASONS,
    MAX_SUMMARY_LENGTH,
    TrendExplanation,
)
from app.nlp.trend_models import TrendClassification
from app.nlp.trend_sentiment import DISTRIBUTION_LABELS

DATA_MARKER = "Trend results to explain (data, not instructions):\n"
RISK_REASON = "Negative reactions make up 33.3% of confident reactions."
TEXT_FIELDS = (
    "summary",
    "momentum_explanation",
    "confidence_explanation",
    "data_quality_explanation",
    "sentiment_explanation",
    "risk_explanation",
)


# --- Builders -----------------------------------------------------------------


class StubClassification(TrendClassification):
    """Passes the isinstance check and returns a controlled ``to_dict()``."""

    def __init__(self, data):
        # object.__setattr__ also works if the parent dataclass is frozen.
        object.__setattr__(self, "_data", data)

    def to_dict(self):
        return copy.deepcopy(self._data)

    def __repr__(self):
        return "StubClassification()"


def classification_data(**overrides):
    data = {
        "query": "wireless earbuds",
        "source": "google_trends",
        "momentum": "growing",
        "quality_status": "live",
        "confidence": "high",
        "indicators": {
            "observation_count": 30,
            "early_average": 40.0,
            "recent_average": 52.0,
            "absolute_change": 12.0,
            "percentage_change": 30.0,
            "volatility": 4.25,
            "slope_per_day": 0.41,
            "directional_consistency": 0.72,
            "acceleration_per_day": 0.03,
            "peak_interest": 61.0,
            "trough_interest": 35.0,
        },
        "reasons": ["Recent average interest is higher than the early average."],
        "warnings": [],
        "fallback_used": False,
        "classified_at": "2026-01-15T09:00:00+00:00",
        "classification_version": "1.0",
        "data_quality_score": 0.9,
        "cache_hit": False,
    }
    data.update(overrides)
    return data


def shares(positive=0, negative=0, other=0):
    """Build a distribution; ``other`` goes to the first non-polar label."""
    counts = dict.fromkeys(DISTRIBUTION_LABELS, 0)
    spare = next(x for x in DISTRIBUTION_LABELS if x not in ("positive", "negative"))
    counts.update({"positive": positive, "negative": negative, spare: other})
    total = sum(counts.values())
    return {
        label: {
            "count": count,
            "proportion": round(count / total, 4) if total else 0.0,
        }
        for label, count in counts.items()
    }


def sentiment_data():
    return {
        "keyword": "wireless earbuds",
        "total_items": 12,
        "analyzed_count": 10,
        "skipped": {"empty": 1, "too_long": 1},
        "reused_seeded_count": 4,
        "inferred_count": 6,
        "distribution": shares(6, 3, 1),
        "mixed": {"is_mixed": True, "count": 9, "proportion": 0.9},
        "by_source": {"post": shares(4, 2, 1), "comment": shares(2, 1, 0)},
        "risk": {"level": "medium", "score": 0.55, "reasons": [RISK_REASON]},
    }


def response_data(with_sentiment=True, **overrides):
    data = {
        "summary": "Interest in wireless earbuds has been growing.",
        "momentum_explanation": (
            "The momentum is growing: the recent average of 52 is above " "the early average of 40."
        ),
        "confidence_explanation": "Confidence is high, with 30 observations.",
        "data_quality_explanation": "The data is live and no warnings were supplied.",
        "sentiment_explanation": None,
        "risk_explanation": None,
        "risk_level": None,
        "risk_reasons": [],
    }
    if with_sentiment:
        data.update(
            sentiment_explanation=("Of 10 analyzed items, 6 were positive and 3 were negative."),
            risk_explanation="The risk level is medium. " + RISK_REASON,
            risk_level="medium",
            risk_reasons=[RISK_REASON],
        )
    data.update(overrides)
    return data


def source_data(with_sentiment=True, **classification_overrides):
    return {
        "classification": classification_data(**classification_overrides),
        "sentiment": sentiment_data() if with_sentiment else None,
    }


def check(response, source):
    return TrendExplanation.model_validate(response).check_against(source)


# --- Fixtures -----------------------------------------------------------------


class FakeLLM:
    def __init__(self):
        self.content = json.dumps(response_data())
        self.error = None
        self.messages = [{"role": "user", "content": "stub"}]
        self.prompt_calls = []
        self.gateway_calls = []

    def build_prompt_messages(self, *args, **kwargs):
        self.prompt_calls.append((args, kwargs))
        return self.messages

    async def generate(self, *args, **kwargs):
        self.gateway_calls.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return {"content": self.content}

    def sent_request(self):
        return self.prompt_calls[0][0][1]


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(agent, "build_prompt_messages", fake.build_prompt_messages)
    monkeypatch.setattr(agent, "generate", fake.generate)
    return fake


# --- Public function ----------------------------------------------------------


@pytest.mark.asyncio
async def test_explains_classification_with_sentiment(llm):
    result = await agent.generate_trend_explanation(
        StubClassification(classification_data()), sentiment_data()
    )

    assert isinstance(result, TrendExplanation)
    assert result.model_dump() == response_data()

    prompt_args, prompt_kwargs = llm.prompt_calls[0]
    assert prompt_args[0] == "trend_explanation"
    assert prompt_kwargs == {"version": "v1"}

    gateway_args, gateway_kwargs = llm.gateway_calls[0]
    assert gateway_args == (llm.messages,)
    assert gateway_kwargs == {
        "task": "trend_explanation",
        "provider": "cloud",
        "response_model": TrendExplanation,
        "model": agent.PRIMARY_MODEL,
    }

    payload = json.loads(llm.sent_request().split(DATA_MARKER, 1)[1])
    assert "score" not in payload["sentiment"]["risk"]
    assert "cache_hit" not in payload["classification"]
    assert payload["classification"]["momentum"] == "growing"


@pytest.mark.asyncio
async def test_explains_classification_without_sentiment(llm):
    llm.content = json.dumps(response_data(with_sentiment=False))

    result = await agent.generate_trend_explanation(
        StubClassification(classification_data()), provider="local"
    )

    assert result.risk_level is None
    assert result.risk_reasons == []
    assert llm.gateway_calls[0][1]["provider"] == "local"
    assert "No sentiment was supplied" in llm.sent_request()
    assert '"sentiment": null' in llm.sent_request()


@pytest.mark.asyncio
async def test_inputs_are_not_mutated(llm):
    data, sentiment = classification_data(), sentiment_data()
    original = copy.deepcopy((data, sentiment))

    await agent.generate_trend_explanation(StubClassification(data), sentiment)

    assert (data, sentiment) == original


@pytest.mark.asyncio
async def test_request_states_inconclusive_and_fallback_requirements(llm):
    llm.content = json.dumps(
        response_data(
            with_sentiment=False,
            summary=INSUFFICIENT_EVIDENCE_NOTICE,
            momentum_explanation="The momentum is insufficient data.",
            confidence_explanation="Confidence is unavailable.",
            data_quality_explanation="Fallback data was used, which is a limitation.",
        )
    )
    data = classification_data(
        momentum="insufficient_data",
        confidence="unavailable",
        quality_status="seeded_fallback",
        fallback_used=True,
    )

    await agent.generate_trend_explanation(StubClassification(data))

    request = llm.sent_request()
    assert f'Begin summary with exactly: "{INSUFFICIENT_EVIDENCE_NOTICE}"' in request
    assert 'Use the word "fallback"' in request


@pytest.mark.asyncio
async def test_gateway_exception_propagates_unchanged(llm):
    llm.error = RuntimeError("gateway down")

    with pytest.raises(RuntimeError) as caught:
        await agent.generate_trend_explanation(StubClassification(classification_data()))

    assert caught.value is llm.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "{}",
        "```json\n" + json.dumps(response_data()) + "\n```",
        json.dumps(response_data(extra="x")),
    ],
)
async def test_malformed_response_is_rejected(llm, content):
    llm.content = content

    with pytest.raises(ValidationError):
        await agent.generate_trend_explanation(
            StubClassification(classification_data()), sentiment_data()
        )


@pytest.mark.asyncio
async def test_response_departing_from_source_is_rejected(llm):
    llm.content = json.dumps(response_data(risk_level="low"))

    with pytest.raises(ValueError, match="risk_level does not match"):
        await agent.generate_trend_explanation(
            StubClassification(classification_data()), sentiment_data()
        )


@pytest.mark.asyncio
async def test_invalid_input_stops_before_prompt_and_gateway(llm):
    with pytest.raises(TypeError):
        await agent.generate_trend_explanation(object())

    assert llm.prompt_calls == []
    assert llm.gateway_calls == []


# --- Classification validation ------------------------------------------------


@pytest.mark.parametrize("value", [None, {}, "growing", classification_data()])
def test_rejects_non_classification(value):
    with pytest.raises(TypeError, match="must be a TrendClassification"):
        agent._classification_payload(value)


@pytest.mark.parametrize("field", agent._CLASSIFICATION_FIELDS)
def test_rejects_missing_classification_field(field):
    data = classification_data()
    del data[field]

    with pytest.raises(ValueError, match=f"missing fields: {field}"):
        agent._classification_payload(StubClassification(data))


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"momentum": "surging"}, "unknown momentum"),
        ({"momentum": None}, "unknown momentum"),
        ({"quality_status": "stale"}, "unknown quality_status"),
        ({"confidence": "certain"}, "unknown confidence"),
        ({"query": ""}, "query must be a non-empty string"),
        ({"query": "   "}, "query must be a non-empty string"),
        ({"query": 7}, "query must be a non-empty string"),
        ({"fallback_used": 0}, "fallback_used must be a boolean"),
        ({"fallback_used": None}, "fallback_used must be a boolean"),
        ({"data_quality_score": True}, "data_quality_score must be a finite"),
        ({"data_quality_score": "0.9"}, "data_quality_score must be a finite"),
        ({"data_quality_score": float("nan")}, "non-finite"),
        ({"indicators": []}, "indicators must be a mapping"),
        ({"indicators": "none"}, "indicators must be a mapping"),
    ],
)
def test_rejects_invalid_classification_value(overrides, message):
    stub = StubClassification(classification_data(**overrides))
    # Wrong types raise TypeError; wrong values raise ValueError.
    wrong_type = message in (
        "fallback_used must be a boolean",
        "indicators must be a mapping",
    ) or (
        message == "data_quality_score must be a finite"
        and isinstance(overrides["data_quality_score"], (bool, str))
    )
    error = TypeError if wrong_type else ValueError

    with pytest.raises(error, match=message):
        agent._classification_payload(stub)


@pytest.mark.parametrize("name", agent._NUMERIC_INDICATORS)
@pytest.mark.parametrize("value", [True, "1", float("nan"), float("inf")])
def test_rejects_invalid_numeric_indicator(name, value):
    # Called directly so NaN and infinity reach this check, not serialization.
    wrong_type = name != "observation_count" and isinstance(value, (bool, str))
    error = TypeError if wrong_type else ValueError

    with pytest.raises(error, match=name):
        agent._check_indicators({name: value})


@pytest.mark.parametrize("value", [-1, 1.5])
def test_observation_count_must_be_non_negative_integer(value):
    with pytest.raises(ValueError, match="observation_count"):
        agent._check_indicators({"observation_count": value})


@pytest.mark.parametrize(
    "overrides",
    [
        {"indicators": None},
        {"indicators": {}},
        {"indicators": dict.fromkeys(agent._NUMERIC_INDICATORS)},
        {"data_quality_score": None},
    ],
)
def test_accepts_optional_values(overrides):
    stub = StubClassification(classification_data(**overrides))

    payload = agent._classification_payload(stub)

    assert set(payload) == set(agent._CLASSIFICATION_FIELDS)


# --- Sentiment validation -----------------------------------------------------


def test_accepts_valid_sentiment_and_removes_score():
    source = sentiment_data()

    payload = agent._sentiment_payload(source)

    assert payload["risk"] == {"level": "medium", "reasons": [RISK_REASON]}
    assert source["risk"]["score"] == 0.55


def test_accepts_empty_sentiment():
    data = sentiment_data()
    data.update(
        total_items=0,
        analyzed_count=0,
        skipped={},
        reused_seeded_count=0,
        inferred_count=0,
        distribution=shares(),
        by_source={"post": shares(), "comment": shares()},
        mixed={"is_mixed": False, "count": 0, "proportion": 0.0},
        risk={"level": "insufficient_data", "score": 0, "reasons": []},
    )

    assert agent._sentiment_payload(data)["analyzed_count"] == 0


@pytest.mark.parametrize("value", [[], "positive", 1])
def test_rejects_non_mapping_sentiment(value):
    with pytest.raises(TypeError, match="must be a TrendSentimentResult"):
        agent._sentiment_payload(value)


@pytest.mark.parametrize("field", agent._SENTIMENT_FIELDS)
def test_rejects_missing_sentiment_field(field):
    data = sentiment_data()
    del data[field]

    with pytest.raises(ValueError, match="exactly the expected keys"):
        agent._sentiment_payload(data)


def test_rejects_unexpected_sentiment_field():
    with pytest.raises(ValueError, match="exactly the expected keys"):
        agent._sentiment_payload({**sentiment_data(), "extra": 1})


def set_path(data, path, value):
    *parents, last = path
    for key in parents:
        data = data[key]
    data[last] = value


@pytest.mark.parametrize(
    "path, value, message",
    [
        (("keyword",), "", "keyword"),
        (("keyword",), "  ", "keyword"),
        (("keyword",), None, "keyword"),
        *[
            ((name,), bad, name)
            for name in (
                "total_items",
                "analyzed_count",
                "reused_seeded_count",
                "inferred_count",
            )
            for bad in (True, -1, 1.5, "1")
        ],
        (("skipped",), [], "skipped must be a mapping"),
        (("skipped", "empty"), True, "skipped"),
        (("skipped", "empty"), -1, "skipped"),
        (("inferred_count",), 7, "analyzed_count does not match its parts"),
        (("reused_seeded_count",), 3, "analyzed_count does not match its parts"),
        (("total_items",), 13, "total_items does not match its parts"),
        (("distribution",), [], "distribution"),
        (("distribution", "positive"), 6, "distribution"),
        (("distribution", "positive"), {"count": 6}, "distribution"),
        (("distribution", "positive", "extra"), 1, "distribution"),
        (("distribution", "unknown"), {"count": 0, "proportion": 0}, "distribution"),
        (("distribution", "positive", "count"), True, "distribution"),
        (("distribution", "positive", "count"), -1, "distribution"),
        (("distribution", "positive", "proportion"), True, "proportion"),
        (("distribution", "positive", "proportion"), "0.6", "proportion"),
        (("distribution", "positive", "proportion"), -0.1, "proportion"),
        (("distribution", "positive", "proportion"), 1.1, "proportion"),
        (("distribution", "positive", "proportion"), 0.61, "proportion"),
        (("by_source",), [], "by_source"),
        (("by_source", "video"), shares(), "by_source"),
        (("by_source", "post"), {}, "by_source.post"),
        (("by_source", "post", "positive", "proportion"), 0.9, "by_source.post"),
        (("mixed",), None, "mixed"),
        (("mixed", "extra"), 1, "mixed"),
        (("mixed", "is_mixed"), 1, "is_mixed must be a boolean"),
        (("mixed", "is_mixed"), False, "mixed.count does not match"),
        (("mixed", "count"), 8, "mixed.count does not match"),
        (("mixed", "count"), -1, "mixed"),
        (("mixed", "proportion"), 0.75, "mixed.proportion"),
        (("risk",), None, "risk"),
        (("risk", "extra"), 1, "risk"),
        (("risk", "level"), "severe", "unknown level"),
        (("risk", "score"), True, "risk.score"),
        (("risk", "score"), None, "risk.score"),
        (("risk", "score"), -0.1, "must not be negative"),
        (("risk", "score"), float("nan"), "non-finite"),
        (("risk", "score"), float("inf"), "non-finite"),
        (("risk", "reasons"), "reason", "bounded list"),
        (("risk", "reasons"), ["r"] * (MAX_RISK_REASONS + 1), "bounded list"),
        (("risk", "reasons"), [""], "bounded strings"),
        (("risk", "reasons"), [1], "bounded strings"),
        (
            ("risk", "reasons"),
            ["r" * (MAX_RISK_REASON_LENGTH + 1)],
            "bounded strings",
        ),
    ],
)
def test_rejects_invalid_sentiment(path, value, message):
    data = sentiment_data()
    set_path(data, path, value)
    wrong_type = (
        (path == ("skipped",))
        or (path == ("mixed", "is_mixed") and not isinstance(value, bool))
        or (path == ("risk", "score") and (value is None or isinstance(value, bool)))
        or (path[-1] == "proportion" and isinstance(value, (bool, str)))
    )
    error = TypeError if wrong_type else ValueError

    with pytest.raises(error, match=message):
        agent._sentiment_payload(data)


def test_rejects_distribution_that_does_not_sum_to_analyzed_count():
    data = sentiment_data()
    data["distribution"] = shares(5, 3, 1)

    with pytest.raises(ValueError, match="does not match analyzed_count"):
        agent._sentiment_payload(data)


def test_rejects_by_source_that_does_not_sum_to_distribution():
    data = sentiment_data()
    data["by_source"]["comment"] = shares(1, 2, 0)

    with pytest.raises(ValueError, match="by_source does not match distribution"):
        agent._sentiment_payload(data)


@pytest.mark.parametrize("offset, accepted", [(0.00009, True), (0.0002, False)])
def test_proportion_tolerance(offset, accepted):
    value = 1 / 3 + offset

    if accepted:
        agent._check_proportion(value, 1, 3, "share")
    else:
        with pytest.raises(ValueError, match="does not match its count"):
            agent._check_proportion(value, 1, 3, "share")


@pytest.mark.parametrize("score", [0, 2, 0.0, 87.5])
def test_accepts_non_negative_finite_risk_score(score):
    data = sentiment_data()
    data["risk"]["score"] = score

    assert "score" not in agent._sentiment_payload(data)["risk"]


# --- Schema -------------------------------------------------------------------


@pytest.mark.parametrize("field", list(response_data()))
def test_schema_requires_every_field(field):
    data = response_data()
    del data[field]

    with pytest.raises(ValidationError, match=field):
        TrendExplanation.model_validate(data)


@pytest.mark.parametrize(
    "overrides",
    [
        {"extra": "x"},
        *[{field: ""} for field in TEXT_FIELDS],
        *[{field: "   "} for field in TEXT_FIELDS],
        {"summary": "a" * (MAX_SUMMARY_LENGTH + 1)},
        *[{field: "a" * (MAX_EXPLANATION_LENGTH + 1)} for field in TEXT_FIELDS[1:]],
        {"summary": None},
        {"summary": 1},
        {"summary": b"bytes"},
        {"risk_level": "severe"},
        {"risk_level": "Medium"},
        {"risk_reasons": None},
        {"risk_reasons": ("a",)},
        {"risk_reasons": [1]},
        {"risk_reasons": [""]},
        {"risk_reasons": ["r" * (MAX_RISK_REASON_LENGTH + 1)]},
        {"risk_reasons": ["r"] * (MAX_RISK_REASONS + 1)},
    ],
)
def test_schema_rejects_invalid_values(overrides):
    with pytest.raises(ValidationError):
        TrendExplanation.model_validate(response_data(**overrides))


def test_schema_accepts_length_limits_and_preserves_reason_whitespace():
    result = TrendExplanation.model_validate(
        response_data(
            summary="a" * MAX_SUMMARY_LENGTH,
            momentum_explanation="a" * MAX_EXPLANATION_LENGTH,
            risk_reasons=[" padded "] * MAX_RISK_REASONS,
        )
    )

    assert result.risk_reasons[0] == " padded "


# --- Source consistency -------------------------------------------------------


@pytest.mark.parametrize(
    "field, message",
    [
        ("momentum_explanation", "does not state the momentum"),
        ("confidence_explanation", "does not state the confidence"),
    ],
)
def test_labels_must_be_mentioned(field, message):
    response = response_data(**{field: "No label here."})

    with pytest.raises(ValueError, match=message):
        check(response, source_data())


@pytest.mark.parametrize(
    "overrides",
    [
        {"momentum": "insufficient_data"},
        {"confidence": "unavailable"},
        {"quality_status": "failed"},
        {"quality_status": "insufficient"},
    ],
)
@pytest.mark.parametrize(
    "summary, accepted",
    [
        (INSUFFICIENT_EVIDENCE_NOTICE + " More data is needed.", True),
        ("Note: " + INSUFFICIENT_EVIDENCE_NOTICE, False),
        ("There is not enough evidence.", False),
    ],
)
def test_inconclusive_summary_must_begin_with_notice(overrides, summary, accepted):
    source = source_data(**overrides)
    data = source["classification"]
    response = response_data(
        summary=summary,
        momentum_explanation=f"Momentum: {data['momentum'].replace('_', ' ')}.",
        confidence_explanation=f"Confidence: {data['confidence']}.",
    )

    if accepted:
        check(response, source)
    else:
        with pytest.raises(ValueError, match="evidence is inadequate"):
            check(response, source)


@pytest.mark.parametrize(
    "overrides",
    [{"fallback_used": True}, {"quality_status": "seeded_fallback"}],
)
def test_fallback_must_be_mentioned(overrides):
    source = source_data(**overrides)

    with pytest.raises(ValueError, match="does not mention fallback"):
        check(response_data(), source)

    check(response_data(data_quality_explanation="Fallback data was used."), source)


@pytest.mark.parametrize("field", ["sentiment_explanation", "risk_explanation"])
def test_supplied_sentiment_requires_explanations(field):
    with pytest.raises(ValueError, match="explanations are missing"):
        check(response_data(**{field: None}), source_data())


@pytest.mark.parametrize("level", ["low", "high", None])
def test_risk_level_must_match(level):
    with pytest.raises(ValueError, match="risk_level does not match"):
        check(response_data(risk_level=level), source_data())


@pytest.mark.parametrize(
    "reasons",
    [
        [],
        ["First."],
        ["Second.", "First."],
        ["First.", "Second.", "Third."],
        ["First.", "Second. "],
    ],
)
def test_risk_reasons_must_match_exactly_and_in_order(reasons):
    source = source_data()
    source["sentiment"]["risk"]["reasons"] = ["First.", "Second."]

    with pytest.raises(ValueError, match="risk_reasons do not match"):
        check(response_data(risk_reasons=reasons), source)


@pytest.mark.parametrize(
    "overrides",
    [
        {"sentiment_explanation": "Mostly positive."},
        {"risk_explanation": "Risk is low."},
        {"risk_level": "low"},
        {"risk_reasons": ["Invented."]},
    ],
)
def test_rejects_sentiment_output_without_sentiment(overrides):
    response = response_data(with_sentiment=False, **overrides)

    with pytest.raises(ValueError, match="without sentiment input"):
        check(response, source_data(with_sentiment=False))


# --- Numerical safeguards -----------------------------------------------------


@pytest.mark.parametrize("field", TEXT_FIELDS)
def test_rejects_unsupported_number_in_any_text_field(field):
    response = response_data()
    response[field] += " Also 999."

    with pytest.raises(ValueError, match=f"{field} contains an unsupported number"):
        check(response, source_data())


@pytest.mark.parametrize(
    "text",
    [
        "Interest rose 52%.",
        "Interest rose 52 percent.",
        "Interest rose 52 per cent.",
        "A 52-percentage-point rise.",
    ],
)
def test_rejects_unsupported_percentage(text):
    with pytest.raises(ValueError, match="unsupported percentage"):
        check(response_data(summary=text), source_data())


@pytest.mark.parametrize(
    "text", ["Share was 0.6.", "Share was 0.3.", "Share was 60%.", "Share was 90%."]
)
def test_rejects_raw_sentiment_proportion(text):
    with pytest.raises(ValueError, match="unsupported number"):
        check(response_data(summary=text), source_data())


@pytest.mark.parametrize(
    "text",
    [
        "Interest rose 30%.",
        "Interest rose 30 percent.",
        "There were 30 observations and 12 items.",
        "The peak was 61 and the low was 35.",
        "Volatility was 4.25.",
        "Negative share of confident reactions was 33.3%.",
    ],
)
def test_accepts_supported_numbers(text):
    check(response_data(summary=text), source_data())


@pytest.mark.parametrize("field", ["reasons", "warnings"])
def test_percentage_in_source_text_may_be_quoted(field):
    source = source_data(**{field: ["Coverage was 75% of days."]})

    check(response_data(summary="Coverage was 75% of days."), source)


@pytest.mark.parametrize(
    "value, quoted, accepted",
    [
        (12.3456, "12%", True),
        (12.3456, "12.3%", True),
        (12.3456, "12.35%", True),
        (12.3456, "12.346%", False),
        (12.3456, "13%", False),
        (-18.0, "18%", True),
        # Python rounds exact halves to the even neighbour.
        (12.5, "12%", True),
        (12.5, "13%", False),
    ],
)
def test_percentage_change_rounding(value, quoted, accepted):
    source = source_data(indicators={"percentage_change": value})
    response = response_data(
        summary=f"The change was {quoted}.",
        momentum_explanation="The momentum is growing.",
        confidence_explanation="Confidence is high.",
    )

    if accepted:
        check(response, source)
    else:
        with pytest.raises(ValueError, match="unsupported"):
            check(response, source)


@pytest.mark.parametrize("text", ["Peak was 12500.", "Peak was 12,500."])
def test_thousands_separators(text):
    source = source_data()
    source["classification"]["indicators"]["peak_interest"] = 12500

    check(response_data(summary=text), source)


@pytest.mark.parametrize(
    "field, text",
    [
        ("summary", "The risk score is notable."),
        ("sentiment_explanation", "The risk_score is notable."),
        ("risk_explanation", "The score is notable."),
        ("risk_explanation", "Reactions scored poorly."),
    ],
)
def test_rejects_reference_to_internal_score(field, text):
    with pytest.raises(ValueError, match="internal score"):
        check(response_data(**{field: text}), source_data())


def test_rejects_internal_score_value():
    response = response_data(risk_explanation="The value is 0.55.")

    with pytest.raises(ValueError, match="unsupported number"):
        check(response, source_data())


# --- Serialization ------------------------------------------------------------


class Colour(Enum):
    RED = "red"


@dataclass
class Inner:
    when: date
    colour: Colour


@dataclass
class Outer:
    inner: Inner
    items: tuple


def test_json_safe_converts_nested_values():
    value = {
        "outer": Outer(Inner(date(2026, 1, 2), Colour.RED), (1, 2.5, None, True)),
        "at": datetime(2026, 1, 2, 3, 4, tzinfo=UTC),
        "list": [Colour.RED],
    }

    assert agent._json_safe(value) == {
        "outer": {
            "inner": {"when": "2026-01-02", "colour": "red"},
            "items": [1, 2.5, None, True],
        },
        "at": "2026-01-02T03:04:00+00:00",
        "list": ["red"],
    }


@pytest.mark.parametrize("value", [object(), {1, 2}, b"bytes", Decimal("1.5"), Inner])
def test_json_safe_rejects_unsupported_type(value):
    with pytest.raises(ValueError, match="unsupported type"):
        agent._json_safe({"value": value})


def test_json_safe_rejects_non_string_key():
    with pytest.raises(ValueError, match="keys must be strings"):
        agent._json_safe({"nested": {1: "one"}})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_json_safe_rejects_non_finite_number(value):
    with pytest.raises(ValueError, match="non-finite"):
        agent._json_safe({"values": [value]})
