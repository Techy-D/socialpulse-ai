
import pytest

from app.llm.prompts.loader import build_prompt_messages, load_prompt


def test_load_caption_prompt_with_topic():
    prompt = load_prompt(
        "caption_generation",
        topic="handmade jewellery",
    )

    assert "handmade jewellery" in prompt
    assert "{topic}" not in prompt


def test_build_prompt_messages():
    messages = build_prompt_messages(
        "caption_generation",
        "Create an Instagram caption.",
        topic="crochet products",
    )

    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert "crochet products" in messages[0]["content"]


def test_missing_prompt_raises_error():
    with pytest.raises(FileNotFoundError):
        load_prompt(
            "unknown_prompt",
            topic="test",
        )


def test_missing_variable_raises_error():
    with pytest.raises(ValueError, match="Missing prompt variable"):
        load_prompt("caption_generation")
