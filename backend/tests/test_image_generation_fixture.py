"""Keeps fixtures/agents/image_generation_result.json in step with the code.

The scenario: Hugging Face is rate limited three times, so the generator falls back to the
placeholder provider. No network is used.
"""

import asyncio
import json
from pathlib import Path

from app.images import generation as g
from app.images.errors import ImageGenerationError

FIXTURE = (
    Path(__file__).resolve().parents[2] / "fixtures" / "agents" / "image_generation_result.json"
)

DRAFT = {
    "platform": "instagram",
    "content": "Handmade silver earrings for everyday style \u2728 #Handmade",
}


class RateLimitedProvider:
    name, model = "huggingface", "black-forest-labs/FLUX.1-schnell"

    async def generate(self, request):
        raise ImageGenerationError("rate_limited", "busy", retryable=True)


def build_summary():
    async def no_wait(_seconds):
        return None

    generator = g.ImageGenerator(
        [RateLimitedProvider(), g.PlaceholderImageProvider()], sleep=no_wait
    )
    result = asyncio.run(
        g.generate_image_for_draft(
            DRAFT, trend_keyword="minimal jewellery", seed=42, generator=generator
        )
    )
    return result.summary()


def test_the_fixture_matches_what_the_code_produces():
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == build_summary()


def test_the_fixture_shows_a_fallback_and_carries_no_image_bytes():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert [a["outcome"] for a in data["attempts"]] == [
        "rate_limited",
        "rate_limited",
        "rate_limited",
        "ok",
    ]
    assert data["provider"] == "placeholder" and data["ai_generated"] is False
    assert data["request"]["prompt"].endswith("no recognisable real people.")
    assert set(data["image"]) == {
        "format",
        "mime_type",
        "width",
        "height",
        "aspect_ratio",
        "size_bytes",
        "sha256",
    }
