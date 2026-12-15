"""Text normalization and deterministic sentiment cache-key utilities."""

from __future__ import annotations

import hashlib
import json
import unicodedata

_ZERO_WIDTH_TRANSLATION = str.maketrans(
    {
        "\u200b": " ",  # Keep the word boundary represented by a zero-width space.
        "\u2060": None,  # Word joiner.
        "\ufeff": None,  # Byte order mark / zero-width no-break space.
    }
)


def normalize_text(text: str) -> str:
    """Normalize Unicode and whitespace while preserving case and meaningful symbols."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")

    normalized = unicodedata.normalize("NFC", text)
    normalized = normalized.translate(_ZERO_WIDTH_TRANSLATION)
    normalized = unicodedata.normalize("NFC", normalized)
    # Keep ZWNJ and ZWJ: they affect Indic-script shaping and emoji sequences.
    return " ".join(normalized.split())


def build_sentiment_cache_key(
    text: str,
    language: str,
    model_name: str,
    model_revision: str = "default",
) -> str:
    """Build a stable SHA-256 key for normalized text and its model context."""
    normalized_text = normalize_text(text)
    for field_name, value in (
        ("language", language),
        ("model_name", model_name),
        ("model_revision", model_revision),
    ):
        if not isinstance(value, str):
            raise TypeError(f"{field_name} must be a string")
        if not value.strip():
            raise ValueError(f"{field_name} must not be empty")

    payload = {
        "text": normalized_text,
        "language": language,
        "model_name": model_name,
        "model_revision": model_revision,
    }
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(serialized).hexdigest()}"
