"""Decode, crop and resize generated images for social platforms."""

from __future__ import annotations

import hashlib
import io
import warnings
from dataclasses import dataclass, field

from PIL import Image, ImageOps, UnidentifiedImageError

from app.images.inspection import inspect_image

PLATFORM_TARGETS = {
    "instagram": (1080, 1350),
    "youtube": (1280, 720),
    "linkedin": (1200, 627),
}

OUTPUT_FORMAT = "JPEG"
OUTPUT_MIME = "image/jpeg"
JPEG_QUALITY = 90
MAX_OUTPUT_BYTES = 5 * 1024 * 1024


class ImageProcessingError(ValueError):
    """Safe, stable image-processing error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ProcessedImage:
    data: bytes = field(repr=False)
    platform: str
    width: int
    height: int
    mime_type: str
    format: str
    size_bytes: int
    sha256: str

    def summary(self) -> dict:
        return {
            "platform": self.platform,
            "width": self.width,
            "height": self.height,
            "mime_type": self.mime_type,
            "format": self.format,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


def process_image(
    image_bytes: bytes,
    platform: str,
) -> ProcessedImage:
    """Validate, decode, center-crop and resize an image."""

    platform = platform.strip().lower()

    if platform not in PLATFORM_TARGETS:
        raise ImageProcessingError(
            "unsupported_platform",
            "This platform is not supported for image processing.",
        )

    # Reuse Day 9 validation before decoding.
    try:
        inspect_image(image_bytes)
    except ValueError as exc:
        raise ImageProcessingError(
            "invalid_input",
            "The supplied image is not a valid supported image.",
        ) from exc

    target_width, target_height = PLATFORM_TARGETS[platform]

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            with Image.open(io.BytesIO(image_bytes)) as source:
                source.load()

                # Respect phone-camera orientation metadata.
                image = ImageOps.exif_transpose(source)

                # JPEG cannot preserve transparency.
                if image.mode in ("RGBA", "LA") or (
                    image.mode == "P" and "transparency" in image.info
                ):
                    rgba = image.convert("RGBA")
                    background = Image.new(
                        "RGBA",
                        rgba.size,
                        (255, 255, 255, 255),
                    )
                    background.alpha_composite(rgba)
                    image = background.convert("RGB")
                else:
                    image = image.convert("RGB")

                # Exact target dimensions, using a center crop.
                image = ImageOps.fit(
                    image,
                    (target_width, target_height),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )

                output = io.BytesIO()
                image.save(
                    output,
                    format=OUTPUT_FORMAT,
                    quality=JPEG_QUALITY,
                    optimize=True,
                )

                data = output.getvalue()

    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise ImageProcessingError(
            "decode_failed",
            "The image could not be safely processed.",
        ) from exc

    if not data or len(data) > MAX_OUTPUT_BYTES:
        raise ImageProcessingError(
            "output_too_large",
            "The processed image exceeds the allowed output size.",
        )

    # Inspect the actual encoded result too.
    try:
        inspected = inspect_image(data, claimed_mime=OUTPUT_MIME)
    except ValueError as exc:
        raise ImageProcessingError(
            "invalid_output",
            "The processed image failed validation.",
        ) from exc

    return ProcessedImage(
        data=data,
        platform=platform,
        width=inspected.width,
        height=inspected.height,
        mime_type=OUTPUT_MIME,
        format="jpeg",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
