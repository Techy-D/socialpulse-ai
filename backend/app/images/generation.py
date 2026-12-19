"""Image generation: providers, retries and fallbacks.

    result = await generate_image_for_draft(draft)        # one call
    result.image.data                                     # the validated image bytes
    result.summary()                                      # plain data, no bytes

How it behaves
    * Providers are tried in the configured order. A temporary problem (rate limit,
      model still loading, timeout, 5xx) is retried with backoff, then the next provider
      is tried. A credentials or quota problem skips to the next provider at once.
    * A content-policy refusal STOPS everything. It is never retried on another
      provider, so a refusal cannot be bypassed by shopping for a lenient one.
    * Whatever a provider returns is validated as a real JPEG, PNG or WebP before it is
      accepted (app.images.inspection). An error page saved as an image is rejected.
    * Error messages are generic. Provider responses, prompts and keys are never logged.

Standard library only; httpx is imported lazily inside the default HTTP function, so the
logic is testable with a fake ``http_post``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import struct
import time
import zlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from app.images.errors import ImageGenerationError
from app.images.inspection import ImageValidationError, InspectedImage, inspect_image
from app.images.prompting import ImageRequest, build_image_request

logger = logging.getLogger(__name__)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_DELAY = 2.0
DEFAULT_MAX_DELAY = 30.0
DEFAULT_BUDGET_SECONDS = 120.0
KNOWN_PROVIDERS = ("huggingface", "azure", "placeholder")

_POLICY_WORDS = (
    "safety",
    "nsfw",
    "policy",
    "content filter",
    "content_filter",
    "contentfilter",
    "moderation",
)


# --------------------------------------------------------------------------
# HTTP seam
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]  # lower-case names
    body: bytes


HttpPost = Callable[[str, dict, dict, float], Awaitable[HttpResponse]]


async def httpx_post(url: str, headers: dict, payload: dict, timeout: float) -> HttpResponse:
    """POST JSON and return the raw response. Network problems become retryable errors."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException:
        raise ImageGenerationError(
            "timeout", "The image provider did not answer in time.", retryable=True
        ) from None
    except httpx.HTTPError:
        raise ImageGenerationError(
            "network_error", "The image provider could not be reached.", retryable=True
        ) from None
    return HttpResponse(
        response.status_code,
        {k.lower(): v for k, v in response.headers.items()},
        response.content,
    )


def _json(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def classify_error(response: HttpResponse) -> ImageGenerationError:
    """Map a failed provider response to a stable error. The provider's own text is NOT
    copied into the message or the logs (it can echo the prompt)."""
    data = _json(response.body)
    status = response.status
    retry_after = _number(response.headers.get("retry-after"))
    if retry_after is None and isinstance(data, dict):
        retry_after = _number(data.get("estimated_time"))

    if status == 429:
        return ImageGenerationError(
            "rate_limited",
            "The image provider is busy. Try again shortly.",
            retryable=True,
            retry_after=retry_after,
        )
    if status == 503 and isinstance(data, dict) and "estimated_time" in data:
        return ImageGenerationError(
            "model_loading",
            "The image model is starting up.",
            retryable=True,
            retry_after=retry_after,
        )
    if status in (500, 502, 503, 504):
        return ImageGenerationError(
            "unavailable",
            "The image provider is temporarily unavailable.",
            retryable=True,
            retry_after=retry_after,
        )
    if status in (401, 403):
        return ImageGenerationError("provider_auth", "The image provider rejected our credentials.")
    if status == 402:
        return ImageGenerationError("quota_exceeded", "The image provider's quota is used up.")
    if status == 404:
        return ImageGenerationError("model_not_found", "The image model was not found.")
    if status in (400, 422):
        text = response.body.decode("utf-8", errors="ignore").lower()
        if any(word in text for word in _POLICY_WORDS):
            return ImageGenerationError(
                "prompt_rejected", "The image provider refused this request."
            )
        return ImageGenerationError("bad_request", "The image provider rejected the request.")
    return ImageGenerationError(
        "unexpected_status", f"The image provider answered with status {status}."
    )


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------


class ImageProvider(Protocol):
    name: str
    model: str

    async def generate(self, request: ImageRequest) -> bytes:
        """Return raw image bytes or raise ImageGenerationError."""


class HuggingFaceFluxProvider:
    """FLUX through the Hugging Face inference API (JSON in, image bytes out).

    The endpoint shape is the documented text-to-image call. It has not been exercised
    against the live service from this code base: run scripts/try_image_generation.py once
    with a real token before relying on it, and adjust HF_IMAGE_API_URL if needed.
    """

    name = "huggingface"

    def __init__(
        self,
        api_token: str,
        *,
        model: str = "black-forest-labs/FLUX.1-schnell",
        base_url: str = "https://router.huggingface.co/hf-inference/models",
        steps: int = 4,
        timeout: float = 60.0,
        http_post: HttpPost = httpx_post,
    ):
        if not api_token:
            raise ImageGenerationError("not_configured", "No Hugging Face token configured.")
        self._token = api_token
        self.model = model
        self._url = f"{base_url.rstrip('/')}/{model}"
        self._steps = steps
        self._timeout = timeout
        self._post = http_post

    async def generate(self, request: ImageRequest) -> bytes:
        parameters: dict[str, Any] = {
            "width": request.width,
            "height": request.height,
            "num_inference_steps": self._steps,
        }
        if request.seed is not None:
            parameters["seed"] = request.seed
        response = await self._post(
            self._url,
            {"Authorization": f"Bearer {self._token}"},
            {"inputs": request.prompt, "parameters": parameters},
            self._timeout,
        )
        if response.status != 200:
            raise classify_error(response)
        content_type = response.headers.get("content-type", "")
        if "json" in content_type or "text" in content_type:
            raise ImageGenerationError(
                "invalid_response", "The image provider did not return an image."
            )
        return response.body


class AzureOpenAIImageProvider:
    """Azure OpenAI image generation (optional). Supports responses with base64 data only.

    Not exercised against a live deployment from this code base. Set the sizes your
    deployment supports in AZURE_OPENAI_IMAGE_SIZES.
    """

    name = "azure"

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        deployment: str,
        *,
        api_version: str = "2025-04-01-preview",
        sizes: Sequence[str] = ("1024x1024", "1792x1024", "1024x1792"),
        timeout: float = 90.0,
        http_post: HttpPost = httpx_post,
    ):
        if not (endpoint and api_key and deployment):
            raise ImageGenerationError(
                "not_configured", "Azure image generation is not configured."
            )
        self._key = api_key
        self.model = deployment
        self._url = (
            f"{endpoint.rstrip('/')}/openai/deployments/{deployment}"
            f"/images/generations?api-version={api_version}"
        )
        self._sizes = tuple(sizes)
        self._timeout = timeout
        self._post = http_post

    def _size_for(self, request: ImageRequest) -> str:
        ratio = request.width / request.height

        def distance(size: str) -> float:
            w, h = (int(x) for x in size.lower().split("x"))
            return abs(math.log((w / h) / ratio))

        return min(self._sizes, key=distance)

    async def generate(self, request: ImageRequest) -> bytes:
        response = await self._post(
            self._url,
            {"api-key": self._key},
            {"prompt": request.prompt, "n": 1, "size": self._size_for(request)},
            self._timeout,
        )
        if response.status != 200:
            raise classify_error(response)
        data = _json(response.body)
        items = data.get("data") if isinstance(data, dict) else None
        first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        encoded = first.get("b64_json")
        if not isinstance(encoded, str):
            raise ImageGenerationError(
                "unsupported_response",
                "The image provider returned a link instead of image data.",
            )
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ImageGenerationError(
                "invalid_response", "The image provider returned damaged image data."
            ) from None


def solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A valid single-colour PNG, built with the standard library."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    row = b"\x00" + bytes(rgb) * width
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * height, 9))
        + chunk(b"IEND", b"")
    )


class PlaceholderImageProvider:
    """A plain coloured image of the right size. NOT an AI image.

    For demos, offline work and tests, and as a last resort when quotas are used up.
    The colour comes from the prompt, so the same prompt always gives the same image.
    """

    name = "placeholder"
    model = "solid-colour"

    async def generate(self, request: ImageRequest) -> bytes:
        digest = hashlib.sha256(request.prompt.encode("utf-8")).digest()
        colour = tuple(80 + digest[i] % 140 for i in range(3))
        return solid_png(request.width, request.height, colour)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# The generator: retries, fallbacks, validation
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Attempt:
    provider: str
    model: str
    attempt: int
    outcome: str  # "ok" or the error code
    retry_in: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "attempt": self.attempt,
            "outcome": self.outcome,
            "retry_in": self.retry_in,
        }


@dataclass(frozen=True)
class GeneratedImageResult:
    image: InspectedImage
    request: ImageRequest
    provider: str
    model: str
    attempts: tuple[Attempt, ...]

    def summary(self) -> dict[str, Any]:
        """Plain data about the result. Contains no image bytes."""
        return {
            "ai_generated": self.provider != "placeholder",
            "provider": self.provider,
            "model": self.model,
            "prompt_version": self.request.prompt_version,
            "request": self.request.describe(),
            "image": self.image.technical(),
            "attempts": [a.as_dict() for a in self.attempts],
        }


class ImageGenerator:
    def __init__(
        self,
        providers: Sequence[ImageProvider],
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
        budget_seconds: float = DEFAULT_BUDGET_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        unconfigured: Sequence[str] = (),
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.providers = list(providers)
        self.unconfigured = tuple(unconfigured)
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._budget = budget_seconds
        self._sleep = sleep
        self._clock = clock

    async def generate(self, request: ImageRequest) -> GeneratedImageResult:
        if not self.providers:
            raise ImageGenerationError("no_provider_configured", "No image provider is configured.")

        attempts: list[Attempt] = []
        started = self._clock()

        for provider in self.providers:
            for number in range(1, self._max_attempts + 1):
                if self._clock() - started > self._budget:
                    attempts.append(
                        Attempt(provider.name, provider.model, number, "time_budget_exceeded")
                    )
                    raise self._all_failed(attempts)
                try:
                    raw = await provider.generate(request)
                except ImageGenerationError as error:
                    if error.code == "prompt_rejected":
                        attempts.append(Attempt(provider.name, provider.model, number, error.code))
                        error.attempts = tuple(attempts)
                        raise  # never try another provider after a policy refusal
                    delay = None
                    if error.retryable and number < self._max_attempts:
                        wanted = (
                            error.retry_after
                            if error.retry_after is not None
                            else self._base_delay * 2 ** (number - 1)
                        )
                        delay = min(wanted, self._max_delay)
                        if self._clock() - started + delay > self._budget:
                            delay = None  # not enough time left to wait here
                    attempts.append(
                        Attempt(provider.name, provider.model, number, error.code, delay)
                    )
                    logger.info(
                        "Image provider %s attempt %d failed: %s", provider.name, number, error.code
                    )
                    if delay is None:
                        break  # next provider
                    await self._sleep(delay)
                    continue

                try:
                    image = inspect_image(raw)
                except ImageValidationError:
                    attempts.append(Attempt(provider.name, provider.model, number, "invalid_image"))
                    logger.info("Image provider %s returned an unusable image", provider.name)
                    break  # next provider
                attempts.append(Attempt(provider.name, provider.model, number, "ok"))
                return GeneratedImageResult(
                    image=image,
                    request=request,
                    provider=provider.name,
                    model=provider.model,
                    attempts=tuple(attempts),
                )

        raise self._all_failed(attempts)

    @staticmethod
    def _all_failed(attempts: list[Attempt]) -> ImageGenerationError:
        return ImageGenerationError(
            "all_providers_failed",
            "Image generation is currently unavailable.",
            retryable=False,
            attempts=tuple(attempts),
        )


# --------------------------------------------------------------------------
# Wiring from settings and the one-call entry point
# --------------------------------------------------------------------------


def build_generator_from_settings(
    settings: Any | None = None,
    *,
    http_post: HttpPost = httpx_post,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> ImageGenerator:
    """Providers listed in IMAGE_GENERATION_PROVIDERS, in order. A listed provider that
    lacks its credentials is left out and reported in ``generator.unconfigured``.
    An unknown name is a configuration error and raises ValueError."""
    if settings is None:
        from app.core.config import settings as app_settings

        settings = app_settings

    names = [
        n.strip().lower()
        for n in str(getattr(settings, "image_generation_providers", "huggingface")).split(",")
        if n.strip()
    ]
    unknown = [n for n in names if n not in KNOWN_PROVIDERS]
    if unknown:
        raise ValueError(f"unknown image provider(s): {unknown}; use {list(KNOWN_PROVIDERS)}")

    timeout = float(getattr(settings, "image_generation_timeout_seconds", 60.0))
    providers: list[ImageProvider] = []
    unconfigured: list[str] = []
    for name in names:
        if name == "huggingface":
            token = getattr(settings, "hf_api_token", "")
            if not token:
                unconfigured.append(name)
                continue
            providers.append(
                HuggingFaceFluxProvider(
                    token,
                    model=getattr(settings, "hf_image_model", "black-forest-labs/FLUX.1-schnell"),
                    base_url=getattr(
                        settings,
                        "hf_image_api_url",
                        "https://router.huggingface.co/hf-inference/models",
                    ),
                    timeout=timeout,
                    http_post=http_post,
                )
            )
        elif name == "azure":
            endpoint = getattr(settings, "azure_openai_endpoint", "")
            key = getattr(settings, "azure_openai_api_key", "")
            deployment = getattr(settings, "azure_openai_image_deployment", "")
            if not (endpoint and key and deployment):
                unconfigured.append(name)
                continue
            providers.append(
                AzureOpenAIImageProvider(
                    endpoint,
                    key,
                    deployment,
                    api_version=getattr(settings, "azure_openai_api_version", "2025-04-01-preview"),
                    timeout=timeout,
                    http_post=http_post,
                )
            )
        else:
            providers.append(PlaceholderImageProvider())
    return ImageGenerator(providers, sleep=sleep, unconfigured=unconfigured)


async def generate_image_for_draft(
    draft: Mapping[str, Any],
    *,
    trend_keyword: str | None = None,
    product_name: str | None = None,
    style: str = "photo",
    seed: int | None = None,
    generator: ImageGenerator | None = None,
) -> GeneratedImageResult:
    """One call: a draft in, a validated generated image out.

    ``draft`` needs ``platform`` and ``content``. Raises ValueError for a bad platform or
    style, and ImageGenerationError for everything that can go wrong while generating.
    """
    request = build_image_request(
        draft,
        trend_keyword=trend_keyword,
        product_name=product_name,
        style=style,
        seed=seed,
    )
    return await (generator or build_generator_from_settings()).generate(request)
