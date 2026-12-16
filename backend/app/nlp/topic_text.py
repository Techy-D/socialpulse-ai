"""Text preparation and deduplication for topic discovery."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence

from app.nlp.text_utils import normalize_text
from app.nlp.topic_models import TopicDocument

_URL_PATTERN = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_WHITESPACE_PATTERN = re.compile(r"\s+")


def normalize_topic_text(text: str) -> str:
    """Normalize Unicode, URLs and whitespace without removing meaningful words."""

    normalized = normalize_text(text)
    normalized = unicodedata.normalize("NFKC", normalized)
    normalized = _URL_PATTERN.sub(" ", normalized)
    normalized = _WHITESPACE_PATTERN.sub(" ", normalized)
    return normalized.strip()


def topic_text_fingerprint(text: str) -> str:
    """Return a deterministic SHA-256 fingerprint of normalized text."""

    normalized = normalize_topic_text(text).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def prepare_documents(
    documents: Sequence[TopicDocument],
    *,
    deduplicate: bool = True,
    min_characters: int = 3,
) -> tuple[list[TopicDocument], list[str]]:
    """Normalize documents and optionally remove duplicate text.

    Returns:
        A list of accepted documents and a list of human-readable warnings.
    """

    if min_characters < 1:
        raise ValueError("min_characters must be positive")

    accepted: list[TopicDocument] = []
    warnings: list[str] = []
    seen: set[str] = set()

    for document in documents:
        normalized = normalize_topic_text(document.text)

        if len(normalized) < min_characters:
            warnings.append(f"Document {document.document_id!r} skipped: text is too short.")
            continue

        fingerprint = topic_text_fingerprint(normalized)

        if deduplicate and fingerprint in seen:
            warnings.append(f"Document {document.document_id!r} skipped: duplicate text.")
            continue

        seen.add(fingerprint)
        accepted.append(document.model_copy(update={"text": normalized}))

    return accepted, warnings
