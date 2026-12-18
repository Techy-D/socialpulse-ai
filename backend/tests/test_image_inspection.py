"""Tests for upload validation and the facts calculated from an image header.

Images are built by hand, so the tests need no imaging library. Only the header
is read by the code under test, so the test files are headers, not full pictures.
"""

import hashlib

import pytest
from image_samples import make_jpeg, make_png, make_webp

from app.images import inspection as ins


def code_of(func, *args):
    with pytest.raises(ins.ImageValidationError) as caught:
        func(*args)
    return caught.value.code


# --- reading the facts ----------------------------------------------------------


def test_png_jpeg_and_webp_dimensions_are_read_from_the_bytes():
    cases = [
        (make_png(640, 480), "png", "image/png", 640, 480),
        (make_png(1080, 1350), "png", "image/png", 1080, 1350),
        (make_jpeg(800, 600), "jpeg", "image/jpeg", 800, 600),
        (make_jpeg(17, 900), "jpeg", "image/jpeg", 17, 900),
        (make_webp("VP8X", 1200, 627), "webp", "image/webp", 1200, 627),
        (make_webp("VP8L", 500, 300), "webp", "image/webp", 500, 300),
        (make_webp("VP8 ", 1024, 768), "webp", "image/webp", 1024, 768),
    ]
    for data, fmt, mime, width, height in cases:
        image = ins.inspect_image(data)
        assert (image.format, image.mime_type) == (fmt, mime)
        assert (image.width, image.height) == (width, height)
        assert image.size_bytes == len(data)


def test_hash_and_technical_facts_are_calculated_in_code():
    data = make_png(640, 480)
    image = ins.inspect_image(data)
    assert image.sha256 == hashlib.sha256(data).hexdigest()
    assert image.aspect_ratio == 1.333  # 640 / 480 = 1.3333
    technical = image.technical()
    assert technical["width"] == 640 and technical["size_bytes"] == len(data)
    assert "data" not in technical


def test_image_bytes_are_never_shown_in_repr():
    image = ins.inspect_image(make_png(64, 64))
    assert "PNG" not in repr(image) and "data=" not in repr(image)


def test_claimed_mime_type_is_compared_but_not_trusted():
    data = make_png(64, 64)
    assert ins.inspect_image(data, "image/png").format == "png"
    assert ins.inspect_image(data, "IMAGE/PNG; charset=binary").format == "png"
    assert ins.inspect_image(data, "application/octet-stream").format == "png"
    assert ins.inspect_image(data, None).format == "png"
    assert code_of(ins.inspect_image, data, "image/jpeg") == "type_mismatch"


# --- rejections -----------------------------------------------------------------


def test_bad_uploads_are_rejected_with_a_stable_code():
    assert code_of(ins.inspect_image, b"") == "empty"
    assert (
        code_of(ins.inspect_image, b"hello, this is not an image" * 20, "image/png")
        == "unsupported_type"
    )
    assert code_of(ins.inspect_image, b"GIF89a" + b"\x00" * 40) == "unsupported_type"
    assert code_of(ins.inspect_image, b"%PDF-1.7 " + b"\x00" * 40) == "unsupported_type"
    assert (
        code_of(ins.inspect_image, b"<svg xmlns='http://www.w3.org/2000/svg'/>")
        == "unsupported_type"
    )


def test_damaged_files_are_rejected():
    assert code_of(ins.inspect_image, b"\x89PNG\r\n\x1a\n" + b"\x00" * 6) == "corrupt"
    assert code_of(ins.inspect_image, b"\xff\xd8\xff\xe0\x00\x10JFIF\x00") == "corrupt"
    assert code_of(ins.inspect_image, make_jpeg(100, 100)[:25]) == "corrupt"
    assert code_of(ins.inspect_image, b"RIFF\x00\x00\x00\x00WEBPVP8X") == "corrupt"


def test_size_and_pixel_limits():
    too_big = make_png(64, 64) + b"\x00" * ins.MAX_BYTES
    assert code_of(ins.inspect_image, too_big) == "too_large"
    assert code_of(ins.inspect_image, make_png(8, 800)) == "too_small"
    assert code_of(ins.inspect_image, make_png(30000, 100)) == "too_many_pixels"
    assert code_of(ins.inspect_image, make_png(9000, 9000)) == "too_many_pixels"
    assert ins.inspect_image(make_png(7000, 7000)).width == 7000  # 49 million pixels is allowed


# --- platform hints -------------------------------------------------------------


def fit(width, height):
    image = ins.inspect_image(make_png(width, height))
    return {item["platform"]: item for item in image.platform_fit()}


def test_platform_fit_for_the_recommended_sizes():
    # 1080x1350 is 4:5 = 0.8: allowed on Instagram, too tall for YouTube and LinkedIn
    tall = fit(1080, 1350)
    assert tall["instagram"]["aspect_ratio_ok"] is True
    assert tall["youtube"]["aspect_ratio_ok"] is False
    assert tall["linkedin"]["aspect_ratio_ok"] is False
    # 1280x720 is 16:9 = 1.778: fine everywhere
    wide = fit(1280, 720)
    assert all(wide[p]["aspect_ratio_ok"] and wide[p]["resolution_ok"] for p in wide)
    # LinkedIn's own recommended size must pass its own check
    assert fit(1200, 627)["linkedin"]["aspect_ratio_ok"] is True


def test_platform_fit_flags_small_images_with_a_note():
    small = fit(300, 300)
    assert small["instagram"]["resolution_ok"] is False
    assert small["youtube"]["resolution_ok"] is False
    assert any("300px" in note for note in small["instagram"]["notes"])
    assert set(small) == {"instagram", "youtube", "linkedin"}
