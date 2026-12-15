"""Tests for text normalization and sentiment cache-key utilities."""

import pytest

from app.nlp.text_utils import build_sentiment_cache_key, normalize_text


def test_normalize_regular_english_text() -> None:
    assert normalize_text("A useful update!") == "A useful update!"


def test_normalize_strips_outer_whitespace_and_collapses_whitespace() -> None:
    assert normalize_text(" \tHello  there!\n\tGood day.  ") == (
        "Hello there! Good day."
    )


def test_normalize_applies_unicode_nfc() -> None:
    assert normalize_text("Cafe\u0301") == "Café"


def test_normalize_preserves_hindi_and_marathi() -> None:
    hindi = "यह बहुत अच्छा है।"
    marathi = "हे खूप छान आहे."

    assert normalize_text(hindi) == hindi
    assert normalize_text(marathi) == marathi


def test_normalize_preserves_punctuation_emoji_and_joiners() -> None:
    text = "Great?! 👩‍💻✨"

    assert normalize_text(text) == text


def test_normalize_removes_safe_zero_width_formatting() -> None:
    assert normalize_text("hello\u200bworld\u2060!\ufeff") == "hello world!"


def test_normalize_remains_nfc_after_removing_word_joiner() -> None:
    assert normalize_text("a\u2060\u0301") == "á"


def test_normalize_empty_string() -> None:
    assert normalize_text("") == ""


@pytest.mark.parametrize("text", [None, 42, b"text"])
def test_normalize_rejects_non_string_input(text: object) -> None:
    with pytest.raises(TypeError, match="text must be a string"):
        normalize_text(text)  # type: ignore[arg-type]


def test_cache_key_is_deterministic_and_does_not_include_text() -> None:
    text = "A private comment"
    key = build_sentiment_cache_key(text, "en", "roberta", "rev-1")

    assert key == build_sentiment_cache_key(text, "en", "roberta", "rev-1")
    assert key.startswith("sha256:")
    assert text not in key


@pytest.mark.parametrize(
    ("language", "model_name", "model_revision"),
    [
        ("hi", "xlm-r", "rev-1"),
        ("en", "different-model", "rev-1"),
        ("en", "roberta", "rev-2"),
        ("en", "roberta", "default"),
    ],
)
def test_different_cache_context_produces_different_key(
    language: str,
    model_name: str,
    model_revision: str,
) -> None:
    original = build_sentiment_cache_key("A comment", "en", "roberta", "rev-1")
    changed = build_sentiment_cache_key(
        "A comment", language, model_name, model_revision
    )

    assert changed != original


def test_different_normalized_text_produces_different_key() -> None:
    first = build_sentiment_cache_key("First comment", "en", "roberta")
    second = build_sentiment_cache_key("Second comment", "en", "roberta")

    assert first != second


def test_equivalent_normalized_text_produces_same_key() -> None:
    first = build_sentiment_cache_key("  Cafe\u0301\t is nice! ", "en", "roberta")
    second = build_sentiment_cache_key("Café is nice!", "en", "roberta")

    assert first == second


@pytest.mark.parametrize("language", ["", " \t "])
def test_cache_key_rejects_empty_language(language: str) -> None:
    with pytest.raises(ValueError, match="language must not be empty"):
        build_sentiment_cache_key("text", language, "roberta")


def test_cache_key_rejects_non_string_language() -> None:
    with pytest.raises(TypeError, match="language must be a string"):
        build_sentiment_cache_key("text", None, "roberta")  # type: ignore[arg-type]


@pytest.mark.parametrize("model_name", ["", "  "])
def test_cache_key_rejects_empty_model_name(model_name: str) -> None:
    with pytest.raises(ValueError, match="model_name must not be empty"):
        build_sentiment_cache_key("text", "en", model_name)


def test_cache_key_rejects_non_string_model_name() -> None:
    with pytest.raises(TypeError, match="model_name must be a string"):
        build_sentiment_cache_key("text", "en", None)  # type: ignore[arg-type]


@pytest.mark.parametrize("model_revision", ["", "  "])
def test_cache_key_rejects_empty_model_revision(model_revision: str) -> None:
    with pytest.raises(ValueError, match="model_revision must not be empty"):
        build_sentiment_cache_key("text", "en", "roberta", model_revision)


def test_cache_key_rejects_non_string_model_revision() -> None:
    with pytest.raises(TypeError, match="model_revision must be a string"):
        build_sentiment_cache_key("text", "en", "roberta", None)  # type: ignore[arg-type]
