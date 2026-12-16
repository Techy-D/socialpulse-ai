"""Tests for topic text normalization and preparation."""

from app.nlp.topic_models import TopicDocument
from app.nlp.topic_text import (
    normalize_topic_text,
    prepare_documents,
    topic_text_fingerprint,
)


def test_normalization_removes_urls_and_normalizes_whitespace():
    assert normalize_topic_text("  Slow   delivery https://example.com  ") == ("Slow delivery")


def test_fingerprint_is_deterministic():
    assert topic_text_fingerprint("Great product") == topic_text_fingerprint("Great   product")


def test_preparation_removes_duplicate_documents():
    documents = [
        TopicDocument(document_id="1", text="Late delivery"),
        TopicDocument(document_id="2", text="Late   delivery"),
        TopicDocument(document_id="3", text="Excellent quality"),
    ]

    accepted, warnings = prepare_documents(documents)

    assert [item.document_id for item in accepted] == ["1", "3"]
    assert len(warnings) == 1
    assert "duplicate" in warnings[0]


def test_preparation_skips_short_documents():
    documents = [
        TopicDocument(document_id="1", text="ok"),
        TopicDocument(document_id="2", text="Good quality"),
    ]

    accepted, warnings = prepare_documents(documents, min_characters=3)

    assert [item.document_id for item in accepted] == ["2"]
    assert len(warnings) == 1
