"""Build an image-generation request from a draft (standard library only).

The image prompt is assembled from the draft's own text plus fixed, reviewed wording:
a style, a platform framing and safety constraints. Nothing from the draft is passed
through unchecked: links, @mentions, hashtags, emoji and control characters are removed,
the length is capped and a small block list is applied before any provider is called.

The block list is defence in depth only. The providers apply their own content filters
and a refusal from them is never retried elsewhere (see generation.py).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.images.errors import ImageGenerationError

PROMPT_VERSION = "v1"

# Sizes asked from the model (multiples of 16). Day 11 crops and resizes to the exact
# per-platform sizes, so these only need the right shape.
PLATFORM_SIZES = {
    "instagram": (1024, 1280),  # 4:5
    "youtube": (1280, 720),  # 16:9
    "linkedin": (1216, 640),  # about 1.9:1
}

PLATFORM_FRAMING = {
    "instagram": "vertical 4:5 composition for a social media feed",
    "youtube": "wide 16:9 composition with calm space on one side for a title",
    "linkedin": "wide professional landscape composition",
}

STYLES = {
    "photo": "realistic photograph, soft natural light, shallow depth of field",
    "illustration": "clean digital illustration, soft shapes, cohesive colour palette",
    "flat_design": "flat vector style, simple shapes, bold colours, plain background",
    "minimal": "minimalist composition, generous empty space, calm neutral colours",
}

CONSTRAINTS = "no text, no letters, no logos, no watermark, no recognisable real people"

MAX_SUBJECT_CHARS = 280
MAX_PROMPT_CHARS = 700

# Clearly unsuitable requests for a brand-content tool. Whole words, any case.
BLOCKED_TERMS = (
    "nude",
    "naked",
    "nsfw",
    "porn",
    "pornographic",
    "sexual",
    "erotic",
    "gore",
    "gory",
    "beheading",
    "mutilation",
    "suicide",
    "self-harm",
    "child abuse",
)

_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MENTION = re.compile(r"@\w+")
_HASHTAG_MARK = re.compile(r"#(?=\w)")
_SPACES = re.compile(r"\s+")
_BLOCKED = re.compile(
    r"(?<!\w)(" + "|".join(re.escape(t) for t in BLOCKED_TERMS) + r")(?!\w)", re.IGNORECASE
)


@dataclass(frozen=True)
class ImageRequest:
    prompt: str
    width: int
    height: int
    platform: str
    style: str
    seed: int | None
    prompt_version: str = PROMPT_VERSION

    def describe(self) -> dict[str, Any]:
        """Everything about the request, as plain data (safe to store or return)."""
        return {
            "prompt": self.prompt,
            "width": self.width,
            "height": self.height,
            "platform": self.platform,
            "style": self.style,
            "seed": self.seed,
            "prompt_version": self.prompt_version,
        }


def clean_text(value: Any) -> str:
    """Plain text for a prompt: no links, mentions, hashtag marks, emoji or control chars."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value)
    text = _URL.sub(" ", text)
    text = _MENTION.sub(" ", text)
    text = _HASHTAG_MARK.sub("", text)
    text = "".join(
        ch if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "So") else " "
        for ch in text
    )
    return _SPACES.sub(" ", text).strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]).rstrip(" ,;:-")


def build_image_request(
    draft: Mapping[str, Any],
    *,
    trend_keyword: str | None = None,
    product_name: str | None = None,
    style: str = "photo",
    seed: int | None = None,
) -> ImageRequest:
    """Turn a draft into an ImageRequest.

    Raises ValueError for an unknown platform or style, and ImageGenerationError
    ("empty_prompt" or "prompt_rejected") when nothing usable or allowed is left.
    """
    platform = str(draft.get("platform") or "").strip().lower()
    if platform not in PLATFORM_SIZES:
        raise ValueError(f"unsupported platform for image generation: {platform!r}")
    if style not in STYLES:
        raise ValueError(f"unknown style {style!r}; choose one of {sorted(STYLES)}")
    if seed is not None and (not isinstance(seed, int) or isinstance(seed, bool) or seed < 0):
        raise ValueError("seed must be a non-negative integer")

    subject = _truncate(clean_text(draft.get("content")), MAX_SUBJECT_CHARS)
    extras = []
    product = clean_text(product_name)
    trend = clean_text(trend_keyword)
    if product:
        extras.append(f"Featuring: {_truncate(product, 80)}")
    if trend:
        extras.append(f"Theme: {_truncate(trend, 80)}")
    if not subject and not extras:
        raise ImageGenerationError(
            "empty_prompt", "The draft has no text to base an image on.", retryable=False
        )

    parts = [p for p in [subject, *extras] if p]
    scene = ". ".join(p.rstrip(".") for p in parts)
    if _BLOCKED.search(scene):
        raise ImageGenerationError(
            "prompt_rejected",
            "The draft contains content that image generation does not support.",
            retryable=False,
        )

    prompt = f"{scene}. {STYLES[style]}. {PLATFORM_FRAMING[platform]}. {CONSTRAINTS}."
    prompt = _truncate(prompt, MAX_PROMPT_CHARS)
    # The fixed constraint wording must survive truncation.
    if not prompt.endswith(CONSTRAINTS + "."):
        keep = MAX_PROMPT_CHARS - len(CONSTRAINTS) - 3
        prompt = f"{_truncate(scene, keep).rstrip('.')}. {CONSTRAINTS}."

    width, height = PLATFORM_SIZES[platform]
    return ImageRequest(
        prompt=prompt,
        width=width,
        height=height,
        platform=platform,
        style=style,
        seed=seed,
    )
