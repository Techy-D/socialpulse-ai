"""Tests for the planned sentiment-model configuration registry."""

import pytest

from app.nlp.model_registry import (
    ENGLISH_MODEL,
    MULTILINGUAL_MODEL,
    get_model_config,
)


def test_english_uses_planned_roberta_model() -> None:
    config = get_model_config("en")

    assert config.language == "en"
    assert config.model_name == ENGLISH_MODEL
    assert config.model_name == "cardiffnlp/twitter-roberta-base-sentiment-latest"


def test_hindi_uses_planned_xlm_roberta_model() -> None:
    config = get_model_config("hi")

    assert config.language == "hi"
    assert config.model_name == MULTILINGUAL_MODEL
    assert config.model_name == "cardiffnlp/twitter-xlm-roberta-base-sentiment"


def test_marathi_uses_planned_xlm_roberta_model() -> None:
    config = get_model_config("mr")

    assert config.language == "mr"
    assert config.model_name == MULTILINGUAL_MODEL


def test_hindi_and_marathi_share_model_identifier() -> None:
    assert get_model_config("hi").model_name == get_model_config("mr").model_name


@pytest.mark.parametrize("language", [" EN ", "Hi", " MR "])
def test_language_code_is_stripped_and_case_insensitive(language: str) -> None:
    assert get_model_config(language).language == language.strip().lower()


@pytest.mark.parametrize("language", ["", " \t "])
def test_empty_language_raises_value_error(language: str) -> None:
    with pytest.raises(ValueError, match="language must be one of"):
        get_model_config(language)


def test_unsupported_language_raises_value_error() -> None:
    with pytest.raises(ValueError, match="Unsupported language"):
        get_model_config("fr")


@pytest.mark.parametrize("language", [None, 7, b"en"])
def test_non_string_language_raises_type_error(language: object) -> None:
    with pytest.raises(TypeError, match="language must be a string"):
        get_model_config(language)  # type: ignore[arg-type]
