"""Configuration registry for the planned sentiment-analysis models."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SentimentModelConfig:
    """Identify the language and pretrained model selected for inference."""

    language: str
    model_name: str


ENGLISH_MODEL = "cardiffnlp/twitter-roberta-base-sentiment-latest"
MULTILINGUAL_MODEL = "cardiffnlp/twitter-xlm-roberta-base-sentiment"

# Hindi and Marathi intentionally share the planned multilingual XLM-R model.
MODEL_CONFIGS: dict[str, SentimentModelConfig] = {
    "en": SentimentModelConfig(language="en", model_name=ENGLISH_MODEL),
    "hi": SentimentModelConfig(language="hi", model_name=MULTILINGUAL_MODEL),
    "mr": SentimentModelConfig(language="mr", model_name=MULTILINGUAL_MODEL),
}


def get_model_config(language: str) -> SentimentModelConfig:
    """Return the planned model configuration for a language code.

    Language codes are matched without regard to case or surrounding whitespace.
    """
    if not isinstance(language, str):
        raise TypeError("language must be a string")

    normalized_language = language.strip().lower()
    if not normalized_language:
        raise ValueError("language must be one of: en, hi, mr")

    try:
        return MODEL_CONFIGS[normalized_language]
    except KeyError as exc:
        raise ValueError(
            f"Unsupported language {language!r}; expected one of: en, hi, mr"
        ) from exc
