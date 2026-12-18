"""Tiny hand-built images for tests (no imaging library needed).

Only the header is real, which is all the code under test reads.
"""

import struct
import zlib


def make_png(width, height):
    def chunk(kind, body):
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b"")


def make_jpeg(width, height):
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    comment = b"\xff\xfe" + struct.pack(">H", 6) + b"hi!!"  # a segment before the frame header
    components = b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, height, width, 3) + components
    return b"\xff\xd8" + app0 + comment + sof0 + b"\xff\xd9"


def make_webp(kind, width, height):
    if kind == "VP8X":
        body = (
            b"VP8X"
            + struct.pack("<I", 10)
            + b"\x00\x00\x00\x00"
            + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little")
        )
    elif kind == "VP8L":
        bits = (width - 1) | ((height - 1) << 14)
        body = b"VP8L" + struct.pack("<I", 5) + b"\x2f" + bits.to_bytes(4, "little")
    else:  # lossy "VP8 "
        body = (
            b"VP8 "
            + struct.pack("<I", 10)
            + b"\x00\x00\x00"
            + b"\x9d\x01\x2a"
            + struct.pack("<HH", width, height)
        )
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body
