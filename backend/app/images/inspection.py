"""Inspect an uploaded image without third-party libraries (standard library only).

Used before an image is sent to a vision model. It decides what is allowed in and
calculates the technical facts in code (size, dimensions, aspect ratio, hash), so
the model never has to guess a number.

What it checks:
    * not empty, not larger than MAX_BYTES
    * the BYTES really are a JPEG, PNG or WebP (the claimed MIME type is only
      compared, never trusted)
    * the header can be read and gives a sane width and height
    * not an absurd number of pixels (protects later decoding, for example Day 11)

It does not decode pixels and never writes the image anywhere.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field

MAX_BYTES = 5 * 1024 * 1024
MIN_SIDE = 16
MAX_SIDE = 20_000
MAX_PIXELS = 50_000_000

ALLOWED_MIME = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}

# Recommended targets (public platform guidance at the time of writing). They only
# feed the "platform_fit" hints and are the sizes the Day 11 pipeline will produce.
# Verify them before relying on them.
PLATFORM_GUIDE = {
    "instagram": {
        "min_ratio": 0.8,
        "max_ratio": 1.92,
        "min_width": 320,
        "target": "1080x1350 or 1080x1080",
    },
    "youtube": {"min_ratio": 1.6, "max_ratio": 1.95, "min_width": 640, "target": "1280x720"},
    "linkedin": {"min_ratio": 1.0, "max_ratio": 1.92, "min_width": 552, "target": "1200x627"},
}


class ImageValidationError(ValueError):
    """The upload is not an acceptable image. ``code`` is stable and safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class InspectedImage:
    data: bytes = field(repr=False)  # never printed or logged
    mime_type: str
    format: str
    width: int
    height: int
    size_bytes: int
    sha256: str

    @property
    def aspect_ratio(self) -> float:
        return round(self.width / self.height, 3)

    def technical(self) -> dict:
        """Facts calculated in code. Contains no image bytes."""
        return {
            "format": self.format,
            "mime_type": self.mime_type,
            "width": self.width,
            "height": self.height,
            "aspect_ratio": self.aspect_ratio,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }

    def platform_fit(self) -> list[dict]:
        """Is the shape inside each platform's recommended range? (a hint, not a rule)"""
        out = []
        for platform, guide in PLATFORM_GUIDE.items():
            ratio_ok = guide["min_ratio"] <= self.aspect_ratio <= guide["max_ratio"]
            width_ok = self.width >= guide["min_width"]
            notes = []
            if not ratio_ok:
                notes.append(
                    f"aspect ratio {self.aspect_ratio} is outside the recommended "
                    f"{guide['min_ratio']} to {guide['max_ratio']}; it may be cropped"
                )
            if not width_ok:
                notes.append(f"width {self.width}px is below the {guide['min_width']}px minimum")
            out.append(
                {
                    "platform": platform,
                    "aspect_ratio_ok": ratio_ok,
                    "resolution_ok": width_ok,
                    "recommended_size": guide["target"],
                    "notes": notes,
                }
            )
        return out


# --------------------------------------------------------------------------
# Header parsing
# --------------------------------------------------------------------------

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# JPEG start-of-frame markers (the SOF family, without DHT C4, JPG C8 and DAC CC)
_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _corrupt(detail: str = "") -> ImageValidationError:
    return ImageValidationError("corrupt", "The image file is damaged or incomplete.")


def _png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise _corrupt()
    return struct.unpack(">II", data[16:24])


def _jpeg_size(data: bytes) -> tuple[int, int]:
    i, n = 2, len(data)
    while i + 3 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:  # fill bytes
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            continue  # standalone markers carry no length
        if marker == 0xD9:  # end of image before any frame header
            break
        if i + 2 > n:
            break
        length = struct.unpack(">H", data[i : i + 2])[0]
        if length < 2:
            raise _corrupt()
        if marker in _SOF:
            if i + 7 > n or length < 7:
                raise _corrupt()
            height, width = struct.unpack(">HH", data[i + 3 : i + 7])
            return width, height
        if marker == 0xDA:  # start of scan reached without a frame header
            break
        i += length
    raise _corrupt()


def _webp_size(data: bytes) -> tuple[int, int]:
    kind = data[12:16]
    if kind == b"VP8X":
        if len(data) < 30:
            raise _corrupt()
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    if kind == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            raise _corrupt()
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if kind == b"VP8 ":
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            raise _corrupt()
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return width, height
    raise _corrupt()


def detect_format(data: bytes) -> str | None:
    if data.startswith(_PNG_MAGIC):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def inspect_image(data: bytes, claimed_mime: str | None = None) -> InspectedImage:
    """Validate an upload and return its facts. Raises ImageValidationError."""
    if not data:
        raise ImageValidationError("empty", "The uploaded file is empty.")
    if len(data) > MAX_BYTES:
        raise ImageValidationError(
            "too_large", f"The image is larger than {MAX_BYTES // (1024 * 1024)} MB."
        )

    fmt = detect_format(data)
    if fmt is None:
        raise ImageValidationError(
            "unsupported_type", "Only JPEG, PNG and WebP images are supported."
        )

    mime = ALLOWED_MIME[fmt]
    claimed = (claimed_mime or "").split(";")[0].strip().lower()
    if claimed and claimed not in ("application/octet-stream", mime):
        raise ImageValidationError(
            "type_mismatch", "The file content does not match its declared type."
        )

    width, height = {"png": _png_size, "jpeg": _jpeg_size, "webp": _webp_size}[fmt](data)
    if width < MIN_SIDE or height < MIN_SIDE:
        raise ImageValidationError(
            "too_small", f"The image must be at least {MIN_SIDE}px on each side."
        )
    if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
        raise ImageValidationError("too_many_pixels", "The image dimensions are too large.")

    return InspectedImage(
        data=data,
        mime_type=mime,
        format=fmt,
        width=width,
        height=height,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
