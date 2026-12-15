"""Unit tests for trend sentiment aggregation and risk flags (engine is mocked)."""

from __future__ import annotations

import pytest

from app.nlp.trend_sentiment import analyze_trend_sentiment

LABELS = ("positive", "negative", "neutral", "low_confidence")
SENTIMENTS = ("positive", "negative", "neutral")


class FakeEngine:
    """Stand-in for SentimentInferenceEngine; records calls, loads no model."""

    def __init__(self, results=None, *, default=("positive", 0.9), fail_languages=(), short=False):
        self.results = results or {}
        self.default = default
        self.fail_languages = set(fail_languages)
        self.short = short
        self.calls: list[tuple[list[str], str]] = []

    def predict(self, texts, language):
        self.calls.append((list(texts), language))
        if language in self.fail_languages:
            raise RuntimeError("model unavailable")
        out = []
        for text in texts:
            value = self.results.get(text, self.default)
            if isinstance(value, tuple):
                value = {"sentiment_label": value[0], "sentiment_score": value[1]}
            out.append(value)
        return out[:-1] if self.short else out


def post(text, language="en", **extra):
    return {"content": text, "language": language, **extra}


def comment(text, language="en", **extra):
    return {"text": text, "language": language, **extra}


def scripted(results, label, score, n, *, kind="post", language="en"):
    """Build n items whose mocked prediction is (label, score)."""
    build = post if kind == "post" else comment
    items = []
    for i in range(n):
        text = f"{kind} {label} {score} {i}"
        results[text] = (label, score)
        items.append(build(text, language))
    return items


def analyze(posts=(), comments=(), *, results=None, engine=None, **kwargs):
    engine = engine or FakeEngine(results)
    result = analyze_trend_sentiment("kw", list(posts), list(comments), engine=engine, **kwargs)
    return result, engine


def counts(result, source=None):
    dist = result["distribution"] if source is None else result["by_source"][source]
    return {label: dist[label]["count"] for label in LABELS}


def assert_accounted(result):
    assert result["total_items"] == result["analyzed_count"] + sum(result["skipped"].values())


# --- Sentiment distribution -------------------------------------------------


@pytest.mark.parametrize("label", SENTIMENTS)
def test_single_sentiment_distribution(label):
    results = {}
    result, _ = analyze(scripted(results, label, 0.9, 5), results=results)

    assert result["analyzed_count"] == 5
    assert result["distribution"][label] == {"count": 5, "proportion": 1.0}
    assert sum(counts(result).values()) == 5
    assert counts(result)[label] == 5
    assert result["mixed"] == {"is_mixed": False, "count": 0, "proportion": 0.0}
    # Negative sentiment alone is not controversy or high risk.
    assert result["risk"]["level"] == "low"
    assert result["risk"]["score"] == (1 if label == "negative" else 0)
    if label == "negative":
        assert any("Negative-dominant" in r for r in result["risk"]["reasons"])
    assert_accounted(result)


def test_genuinely_mixed_reactions():
    results = {}
    posts = scripted(results, "positive", 0.9, 4) + scripted(results, "negative", 0.9, 2)
    result, _ = analyze(posts, results=results)

    assert result["mixed"] == {"is_mixed": True, "count": 6, "proportion": 1.0}
    assert result["risk"]["level"] == "medium"
    assert result["risk"]["score"] == 2
    assert "Divided" in result["risk"]["reasons"][0]


def test_not_mixed_when_minority_is_small():
    results = {}
    posts = scripted(results, "positive", 0.9, 5) + scripted(results, "negative", 0.9, 1)
    result, _ = analyze(posts, results=results)

    assert result["mixed"]["is_mixed"] is False
    assert result["risk"]["level"] == "low"


def test_mixed_at_exact_threshold():
    results = {}
    posts = scripted(results, "positive", 0.9, 6) + scripted(results, "negative", 0.9, 2)
    result, _ = analyze(posts, results=results)

    assert result["mixed"]["is_mixed"] is True  # 25% of confident reactions


# --- Low confidence ---------------------------------------------------------


def test_low_confidence_is_separate_from_mixed():
    results = {}
    posts = scripted(results, "positive", 0.9, 5) + scripted(results, "negative", 0.4, 5)
    result, _ = analyze(posts, results=results)

    assert counts(result) == {
        "positive": 5,
        "negative": 0,
        "neutral": 0,
        "low_confidence": 5,
    }
    assert result["distribution"]["low_confidence"]["proportion"] == 0.5
    assert result["mixed"]["is_mixed"] is False
    assert "mixed" not in result["distribution"]


def test_low_confidence_share_is_reported_in_risk_reasons():
    results = {}
    posts = scripted(results, "positive", 0.9, 5) + scripted(results, "neutral", 0.3, 4)
    result, _ = analyze(posts, results=results)

    assert result["distribution"]["low_confidence"]["count"] == 4
    assert any("low-confidence" in r for r in result["risk"]["reasons"])
    assert result["risk"]["level"] == "low"


def test_confidence_threshold_is_inclusive():
    results = {"edge ok": ("positive", 0.55), "edge low": ("positive", 0.549)}
    result, _ = analyze([post("edge ok"), post("edge low")], results=results)

    assert counts(result)["positive"] == 1
    assert counts(result)["low_confidence"] == 1


def test_custom_min_confidence():
    results = {}
    result, _ = analyze(scripted(results, "positive", 0.9, 5), results=results, min_confidence=0.95)

    assert counts(result)["low_confidence"] == 5
    assert result["risk"]["level"] == "insufficient_data"


@pytest.mark.parametrize("value", [-0.1, 1.1])
def test_invalid_min_confidence_raises(value):
    with pytest.raises(ValueError):
        analyze_trend_sentiment("kw", [], [], engine=FakeEngine(), min_confidence=value)


# --- Risk levels ------------------------------------------------------------


def test_insufficient_data_with_few_items():
    results = {}
    result, _ = analyze(scripted(results, "negative", 0.9, 4), results=results)

    assert result["risk"]["level"] == "insufficient_data"
    assert result["risk"]["score"] == 0
    assert "4 confident" in result["risk"]["reasons"][0]


def test_insufficient_data_when_all_predictions_low_confidence():
    results = {}
    result, _ = analyze(scripted(results, "positive", 0.3, 8), results=results)

    assert result["risk"]["level"] == "insufficient_data"
    assert counts(result)["low_confidence"] == 8


def test_low_risk_for_uniform_positive():
    results = {}
    result, _ = analyze(scripted(results, "positive", 0.9, 6), results=results)

    assert result["risk"]["level"] == "low"
    assert result["risk"]["score"] == 0


def test_high_risk_from_backlash_division_and_negativity():
    results = {}
    posts = scripted(results, "positive", 0.9, 3)
    comments = scripted(results, "negative", 0.9, 3, kind="comment")
    result, _ = analyze(posts, comments, results=results)

    reasons = result["risk"]["reasons"]
    assert result["risk"]["level"] == "high"
    assert result["risk"]["score"] == 5  # divided 2 + backlash 2 + negative 1
    assert any("Backlash" in r for r in reasons)
    assert any("Divided" in r for r in reasons)


def test_backlash_without_mixed_reactions():
    results = {}
    posts = scripted(results, "neutral", 0.9, 3)
    comments = scripted(results, "negative", 0.9, 3, kind="comment")
    result, _ = analyze(posts, comments, results=results)

    assert result["mixed"]["is_mixed"] is False
    assert result["risk"]["score"] == 3
    assert result["risk"]["level"] == "high"
    assert any("Backlash" in r for r in result["risk"]["reasons"])


def test_no_backlash_when_posts_are_also_negative():
    results = {}
    posts = scripted(results, "negative", 0.9, 3)
    comments = scripted(results, "negative", 0.9, 3, kind="comment")
    result, _ = analyze(posts, comments, results=results)

    assert result["risk"]["level"] == "low"
    assert not any("Backlash" in r for r in result["risk"]["reasons"])


def test_backlash_requires_minimum_group_sizes():
    results = {}
    posts = scripted(results, "positive", 0.9, 2)
    comments = scripted(results, "negative", 0.9, 3, kind="comment")
    result, _ = analyze(posts, comments, results=results)

    assert not any("Backlash" in r for r in result["risk"]["reasons"])


def test_high_risk_capped_to_medium_by_low_confidence():
    results = {}
    posts = scripted(results, "positive", 0.9, 3) + scripted(results, "neutral", 0.3, 6)
    comments = scripted(results, "negative", 0.9, 3, kind="comment")
    result, _ = analyze(posts, comments, results=results)

    assert result["risk"]["score"] == 5
    assert result["risk"]["level"] == "medium"
    assert any("capped" in r for r in result["risk"]["reasons"])


# --- Seeded predictions and engine calls ------------------------------------


def test_seeded_flat_predictions_are_reused_without_engine_call():
    posts = [post(f"seeded {i}", sentiment_label="positive", sentiment_score=0.9) for i in range(5)]
    result, engine = analyze(posts)

    assert engine.calls == []
    assert result["reused_seeded_count"] == 5
    assert result["inferred_count"] == 0
    assert counts(result)["positive"] == 5


def test_seeded_nested_sentiment_is_reused():
    nested = {"sentiment_label": " Negative ", "sentiment_score": 0.8, "language": "hi"}
    result, engine = analyze([{"content": "t", "sentiment": nested}])

    assert engine.calls == []
    assert counts(result)["negative"] == 1


def test_seeded_prediction_without_language_is_reused():
    item = {"content": "t", "sentiment_label": "neutral", "sentiment_score": 0.7}
    result, engine = analyze([item])

    assert engine.calls == []
    assert counts(result)["neutral"] == 1


def test_low_confidence_seeded_prediction_is_bucketed():
    result, engine = analyze([post("t", sentiment_label="positive", sentiment_score=0.3)])

    assert engine.calls == []
    assert counts(result)["low_confidence"] == 1


def test_engine_only_receives_unseeded_texts():
    seeded = [
        post(f"seeded {i}", sentiment_label="positive", sentiment_score=0.9) for i in range(2)
    ]
    result, engine = analyze(seeded + [post("fresh 0"), post("fresh 1")])

    assert engine.calls == [(["fresh 0", "fresh 1"], "en")]
    assert result["reused_seeded_count"] == 2
    assert result["inferred_count"] == 2
    assert result["analyzed_count"] == 4


@pytest.mark.parametrize(
    "bad",
    [
        {"sentiment_label": "angry", "sentiment_score": 0.9},
        {"sentiment_label": "positive", "sentiment_score": 1.5},
        {"sentiment_label": "positive", "sentiment_score": float("nan")},
        {"sentiment_label": "positive", "sentiment_score": True},
        {"sentiment_label": "positive", "sentiment_score": "0.9"},
        {"sentiment_label": "positive"},
    ],
)
def test_invalid_seeded_prediction_falls_back_to_inference(bad):
    result, engine = analyze([post("seeded text", **bad)])

    assert engine.calls == [(["seeded text"], "en")]
    assert result["reused_seeded_count"] == 0
    assert result["inferred_count"] == 1
    assert counts(result)["positive"] == 1  # the engine's answer


def test_seeded_prediction_from_other_language_is_not_reused():
    seeded = {"sentiment_label": "negative", "sentiment_score": 0.9, "language": "en"}
    result, engine = analyze([post("t", "hi", sentiment=seeded)])

    assert engine.calls == [(["t"], "hi")]
    assert counts(result)["positive"] == 1


def test_seeded_prediction_without_usable_text_is_not_counted():
    item = post("", "en", sentiment_label="positive", sentiment_score=0.9)
    result, engine = analyze([item])

    assert engine.calls == []
    assert result["analyzed_count"] == 0
    assert result["reused_seeded_count"] == 0
    assert result["skipped"] == {"missing_text": 1}


def test_seeded_with_unsupported_language_is_skipped():
    seeded = {"sentiment_label": "positive", "sentiment_score": 0.9, "language": "fr"}
    result, engine = analyze([{"content": "t", "sentiment": seeded}])

    assert engine.calls == []
    assert result["skipped"] == {"unsupported_language": 1}


def test_no_engine_needed_when_everything_is_seeded_or_empty():
    seeded = post("t", sentiment_label="positive", sentiment_score=0.9)
    result = analyze_trend_sentiment("kw", [seeded])  # engine omitted

    assert counts(result)["positive"] == 1
    assert analyze_trend_sentiment("kw")["analyzed_count"] == 0


# --- Text selection ---------------------------------------------------------


def test_post_prefers_content_over_title():
    _, engine = analyze([{"content": "body", "title": "headline", "language": "en"}])
    assert engine.calls == [(["body"], "en")]


@pytest.mark.parametrize("content", [None, "", "   "])
def test_post_falls_back_to_title(content):
    _, engine = analyze([{"content": content, "title": "headline", "language": "en"}])
    assert engine.calls == [(["headline"], "en")]


def test_comment_prefers_text_and_falls_back_to_content():
    _, engine = analyze(
        comments=[
            {"text": "primary", "content": "other", "language": "en"},
            {"text": None, "content": "fallback", "language": "en"},
        ]
    )
    assert engine.calls == [(["primary", "fallback"], "en")]


def test_text_is_normalized_before_inference():
    _, engine = analyze([post("  hello   world \n")])
    assert engine.calls == [(["hello world"], "en")]


@pytest.mark.parametrize(
    "item",
    [
        {"language": "en"},
        {"content": None, "title": None, "language": "en"},
        {"content": "   ", "language": "en"},
        {"content": 123, "language": "en"},
    ],
)
def test_missing_text_is_skipped(item):
    result, engine = analyze([item])

    assert engine.calls == []
    assert result["analyzed_count"] == 0
    assert result["skipped"] == {"missing_text": 1}
    assert_accounted(result)


# --- Language handling ------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "text"),
    [("en", "this is great"), ("hi", "यह बहुत अच्छा है"), ("mr", "हे खूप छान आहे")],
)
def test_supported_languages_reach_engine(language, text):
    result, engine = analyze([post(text, language)])

    assert engine.calls == [([text], language)]
    assert result["analyzed_count"] == 1


def test_language_code_is_normalized():
    _, engine = analyze([post("t", " HI ")])
    assert engine.calls == [(["t"], "hi")]


def test_one_engine_call_per_language():
    _, engine = analyze([post("e1", "en"), post("h1", "hi"), post("e2", "en"), post("m1", "mr")])

    assert sorted(language for _, language in engine.calls) == ["en", "hi", "mr"]
    assert (["e1", "e2"], "en") in engine.calls


def test_language_comes_from_seeded_sentiment_when_not_explicit():
    seeded = {"sentiment_label": "bogus", "sentiment_score": 0.9, "language": "mr"}
    _, engine = analyze([{"content": "t", "sentiment": seeded}])

    assert engine.calls == [(["t"], "mr")]


def test_default_language_is_used_when_item_has_none():
    _, engine = analyze([{"content": "t"}], default_language="hi")
    assert engine.calls == [(["t"], "hi")]


def test_invalid_default_language_raises():
    with pytest.raises(ValueError):
        analyze_trend_sentiment("kw", [], [], engine=FakeEngine(), default_language="fr")


def test_missing_language_is_skipped():
    result, engine = analyze([{"content": "t"}])

    assert engine.calls == []
    assert result["skipped"] == {"missing_language": 1}


@pytest.mark.parametrize("language", ["fr", "xx", 5])
def test_unsupported_language_is_skipped_even_with_default(language):
    result, engine = analyze([post("t", language), post("ok", "en")], default_language="en")

    assert engine.calls == [(["ok"], "en")]
    assert result["skipped"] == {"unsupported_language": 1}
    assert result["analyzed_count"] == 1
    assert_accounted(result)


# --- Comments inheriting parent language ------------------------------------


def test_comment_inherits_parent_post_language():
    _, engine = analyze(
        [post("post text", "hi", id="p1")], [{"post_id": "p1", "text": "comment text"}]
    )
    assert engine.calls == [(["post text", "comment text"], "hi")]


def test_comment_inherits_language_from_post_without_text():
    result, engine = analyze([{"id": "p1", "language": "mr"}], [{"post_id": "p1", "text": "c"}])

    assert engine.calls == [(["c"], "mr")]
    assert result["skipped"] == {"missing_text": 1}


def test_comment_inherits_language_from_parent_seeded_sentiment():
    seeded = {"sentiment_label": "positive", "sentiment_score": 0.9, "language": "hi"}
    _, engine = analyze(
        [{"id": "p1", "content": "t", "sentiment": seeded}],
        [{"post_id": "p1", "text": "c"}],
    )
    assert engine.calls == [(["c"], "hi")]


def test_comment_explicit_language_overrides_parent():
    _, engine = analyze(
        [post("t", "hi", id="p1")], [{"post_id": "p1", "text": "c", "language": "en"}]
    )
    assert (["c"], "en") in engine.calls


def test_comment_post_id_matches_across_types():
    _, engine = analyze([{"id": 1, "language": "hi"}], [{"post_id": "1", "text": "c"}])
    assert engine.calls == [(["c"], "hi")]


def test_comment_does_not_inherit_unsupported_parent_language():
    posts = [{"id": "p1", "content": "t", "language": "fr"}]
    comments = [{"post_id": "p1", "text": "c"}]

    result, engine = analyze(posts, comments)
    assert engine.calls == []
    assert result["skipped"] == {"unsupported_language": 1, "missing_language": 1}

    _, engine = analyze(posts, comments, default_language="en")
    assert engine.calls == [(["c"], "en")]


def test_comment_with_unknown_parent_has_no_language():
    result, _ = analyze(comments=[{"post_id": "nope", "text": "c"}])
    assert result["skipped"] == {"missing_language": 1}


# --- Empty and invalid input ------------------------------------------------


@pytest.mark.parametrize("args", [(), (None, None), ([], [])])
def test_empty_inputs(args):
    engine = FakeEngine()
    result = analyze_trend_sentiment("  topic  ", *args, engine=engine)

    assert engine.calls == []
    assert result["keyword"] == "topic"
    assert result["total_items"] == 0
    assert result["analyzed_count"] == 0
    assert result["skipped"] == {}
    assert all(result["distribution"][label] == {"count": 0, "proportion": 0.0} for label in LABELS)
    assert result["mixed"] == {"is_mixed": False, "count": 0, "proportion": 0.0}
    assert result["risk"]["level"] == "insufficient_data"


@pytest.mark.parametrize("keyword", ["", "   ", None, 5])
def test_invalid_keyword_raises(keyword):
    with pytest.raises(ValueError):
        analyze_trend_sentiment(keyword, [], [], engine=FakeEngine())


# --- Invalid inference output and failures ----------------------------------


def _raw(label, score):
    return {"sentiment_label": label, "sentiment_score": score}


@pytest.mark.parametrize(
    "bad",
    [
        _raw("angry", 0.9),
        _raw(None, 0.9),
        _raw("positive", float("nan")),
        _raw("positive", float("inf")),
        _raw("positive", 1.01),
        _raw("positive", -0.1),
        _raw("positive", True),
        _raw("positive", "0.9"),
        _raw("positive", None),
        {},
        None,
    ],
)
def test_invalid_inference_results_are_skipped_and_counted(bad):
    results = {"bad": bad}
    posts = scripted(results, "positive", 0.9, 5) + [post("bad")]
    result, _ = analyze(posts, results=results)

    assert result["analyzed_count"] == 5
    assert result["inferred_count"] == 5
    assert result["skipped"] == {"invalid_prediction": 1}
    assert result["distribution"]["positive"] == {"count": 5, "proportion": 1.0}
    assert_accounted(result)


def test_inference_results_are_normalized_and_bounds_accepted():
    results = {
        "a": _raw(" POSITIVE ", 1),
        "b": _raw("neutral", 0.0),
        "c": _raw("negative", 1.0),
    }
    result, _ = analyze([post("a"), post("b"), post("c")], results=results)

    assert result["analyzed_count"] == 3
    assert counts(result) == {
        "positive": 1,
        "negative": 1,
        "neutral": 0,
        "low_confidence": 1,
    }


def test_failure_in_one_language_does_not_affect_others():
    results = {}
    posts = scripted(results, "positive", 0.9, 5) + [post("h1", "hi"), post("h2", "hi")]
    engine = FakeEngine(results, fail_languages={"hi"})
    result, _ = analyze(posts, engine=engine)

    assert result["analyzed_count"] == 5
    assert result["skipped"] == {"inference_failed": 2}
    assert result["distribution"]["positive"]["proportion"] == 1.0
    assert_accounted(result)


def test_result_count_mismatch_fails_the_whole_group():
    engine = FakeEngine(short=True)
    result, _ = analyze([post("a"), post("b"), post("c")], engine=engine)

    assert result["analyzed_count"] == 0
    assert result["skipped"] == {"inference_failed": 3}
    assert result["risk"]["level"] == "insufficient_data"


def test_total_engine_failure_does_not_raise():
    engine = FakeEngine(fail_languages={"en", "hi", "mr"})
    result, _ = analyze([post("a")], [comment("b", "hi")], engine=engine)

    assert result["analyzed_count"] == 0
    assert result["skipped"] == {"inference_failed": 2}


# --- Proportions and per-source distributions -------------------------------


def test_proportions_sum_to_one_for_uneven_splits():
    results = {}
    posts = (
        scripted(results, "positive", 0.9, 1)
        + scripted(results, "negative", 0.9, 1)
        + scripted(results, "neutral", 0.9, 1)
    )
    result, _ = analyze(posts, results=results)

    proportions = [result["distribution"][label]["proportion"] for label in LABELS]
    assert sum(proportions) == pytest.approx(1.0)
    assert all(0.3333 <= p <= 0.3334 for p in proportions[:3])
    assert result["distribution"]["low_confidence"]["proportion"] == 0.0


def test_per_source_distributions_use_their_own_denominators():
    results = {}
    posts = scripted(results, "positive", 0.9, 2)
    comments = (
        scripted(results, "negative", 0.9, 1, kind="comment")
        + scripted(results, "neutral", 0.9, 1, kind="comment")
        + scripted(results, "positive", 0.3, 2, kind="comment")
    )
    result, _ = analyze(posts, comments, results=results)

    assert set(result["distribution"]) == set(LABELS)
    assert set(result["by_source"]) == {"post", "comment"}
    assert counts(result) == {
        "positive": 2,
        "negative": 1,
        "neutral": 1,
        "low_confidence": 2,
    }
    assert counts(result, "post") == {
        "positive": 2,
        "negative": 0,
        "neutral": 0,
        "low_confidence": 0,
    }
    assert counts(result, "comment") == {
        "positive": 0,
        "negative": 1,
        "neutral": 1,
        "low_confidence": 2,
    }

    overall = result["distribution"]
    assert overall["positive"]["proportion"] == pytest.approx(0.3333)
    assert overall["negative"]["proportion"] == pytest.approx(0.1667)
    assert overall["low_confidence"]["proportion"] == pytest.approx(0.3333)
    assert result["by_source"]["post"]["positive"]["proportion"] == 1.0
    assert result["by_source"]["comment"]["negative"]["proportion"] == 0.25
    assert result["by_source"]["comment"]["low_confidence"]["proportion"] == 0.5

    for dist in (result["distribution"], *result["by_source"].values()):
        assert sum(dist[label]["proportion"] for label in LABELS) == pytest.approx(1.0)
    for label in LABELS:
        assert counts(result)[label] == (
            counts(result, "post")[label] + counts(result, "comment")[label]
        )


def test_source_without_items_has_zero_proportions():
    results = {}
    result, _ = analyze(scripted(results, "positive", 0.9, 5), results=results)

    assert all(
        result["by_source"]["comment"][label] == {"count": 0, "proportion": 0.0} for label in LABELS
    )
