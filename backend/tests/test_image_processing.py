import io

import pytest
from PIL import Image

from app.images.processing import (
    PLATFORM_TARGETS,
    ImageProcessingError,
    process_image,
)


def make_image(width=800, height=600, mode="RGB"):
    image = Image.new(mode, (width, height), "red")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize(
    "platform",
    ["instagram", "youtube", "linkedin"],
)
def test_process_image_returns_exact_platform_dimensions(platform):
    result = process_image(make_image(), platform)

    assert (result.width, result.height) == PLATFORM_TARGETS[platform]
    assert result.format == "jpeg"
    assert result.mime_type == "image/jpeg"
    assert result.size_bytes == len(result.data)
    assert len(result.sha256) == 64


def test_processed_image_can_be_opened_by_pillow():
    result = process_image(make_image(), "instagram")

    with Image.open(io.BytesIO(result.data)) as image:
        assert image.format == "JPEG"
        assert image.size == (1080, 1350)


def test_processing_does_not_stretch_image():
    result = process_image(make_image(1200, 600), "youtube")

    assert (result.width, result.height) == (1280, 720)


def test_transparent_image_is_converted_safely():
    result = process_image(
        make_image(800, 600, "RGBA"),
        "instagram",
    )

    with Image.open(io.BytesIO(result.data)) as image:
        assert image.mode == "RGB"


def test_unsupported_platform_is_rejected():
    with pytest.raises(ImageProcessingError) as caught:
        process_image(make_image(), "tiktok")

    assert caught.value.code == "unsupported_platform"


@pytest.mark.parametrize("data", [b"", b"not-an-image"])
def test_invalid_image_is_rejected(data):
    with pytest.raises(ImageProcessingError):
        process_image(data, "instagram")


def test_unknown_platform_does_not_process_image():
    with pytest.raises(ImageProcessingError):
        process_image(b"invalid", "unknown")
