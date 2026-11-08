"""Recover MPEG-TS segments that a provider packed inside an image.

Some CDNs only accept images, so providers upload each HLS segment as a real
PNG whose pixel bytes carry the segment: the magic ``TIKTIKPX``, a 4-byte
big-endian payload length, then the gzip-compressed MPEG-TS. Unlike a fake
image header glued in front of plain TS (which ``ts_normalize.find_ts_start``
skips), the TS bytes here are compressed and PNG-filtered, so the image has
to be decoded.

DaddyLive's player (the reference for these formats) reads only the RGB
samples of an RGBA image, and also accepts a ``TIKTIKTSGZ`` marker followed
directly by gzip-compressed TS (no image decoding needed).
"""

import io
import struct
import zlib
from typing import Optional

from ts_normalize import find_ts_start

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PIXEL_PAYLOAD_MAGIC = b"TIKTIKPX"
GZIP_PAYLOAD_MAGIC = b"TIKTIKTSGZ"
# How far into a segment to look for GZIP_PAYLOAD_MAGIC.
GZIP_MAGIC_SEARCH_BYTES = 64 * 1024
# A segment is a few MB; refuse anything that would decode or inflate to more.
MAX_DECODED_BYTES = 64 * 1024 * 1024
_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}  # PNG colour type -> samples per pixel (8-bit)


def _png_pixel_bytes(width: int, height: int, bit_depth: int, colour_type: int) -> Optional[int]:
    channels = _CHANNELS.get(colour_type)
    if channels is None or bit_depth != 8 or width <= 0 or height <= 0:
        return None
    return width * height * channels


def unwrap_image_segment(data: bytes) -> Optional[bytes]:
    """The MPEG-TS packed inside a PNG segment, or None when `data` isn't one
    (callers then treat it as before)."""
    if not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR" or len(data) < 33:
        return None
    width, height, bit_depth, colour_type = struct.unpack(">IIBB", data[16:26])
    size = _png_pixel_bytes(width, height, bit_depth, colour_type)
    if size is None or size > MAX_DECODED_BYTES:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            # The payload is spread over the R, G and B samples only.
            pixels = (image if image.mode in ("RGB", "L") else image.convert("RGB")).tobytes()
    except Exception:
        return None
    if not pixels.startswith(PIXEL_PAYLOAD_MAGIC) or len(pixels) < 12:
        return None
    (length,) = struct.unpack(">I", pixels[8:12])
    if length > len(pixels) - 12:
        return None
    return _gunzip_ts(pixels[12:12 + length])


def _gunzip_ts(payload: bytes) -> Optional[bytes]:
    try:
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)  # gzip framing
        ts = inflater.decompress(payload, MAX_DECODED_BYTES)
    except zlib.error:
        return None
    if inflater.unconsumed_tail or find_ts_start(ts) != 0:
        return None
    return ts


def needs_unwrap(data: bytes) -> bool:
    """Whether `data` may be a packed segment worth unwrap_segment()."""
    return data.startswith(PNG_SIGNATURE) or GZIP_PAYLOAD_MAGIC in data[:GZIP_MAGIC_SEARCH_BYTES]


def unwrap_segment(data: bytes) -> Optional[bytes]:
    """The MPEG-TS packed inside `data` (PNG pixels, or gzip behind a
    TIKTIKTSGZ marker), or None when it isn't packed."""
    if data.startswith(PNG_SIGNATURE):
        return unwrap_image_segment(data)
    at = data.find(GZIP_PAYLOAD_MAGIC, 0, GZIP_MAGIC_SEARCH_BYTES)
    if at < 0:
        return None
    return _gunzip_ts(data[at + len(GZIP_PAYLOAD_MAGIC):])


def _first_png_row(data: bytes) -> Optional[bytes]:
    """The unfiltered RGB samples of a PNG's first row, decoded from however
    much of the file `data` holds (a probe reads only the start of a
    segment), or None."""
    if not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR" or len(data) < 33:
        return None
    width, _height, bit_depth, colour_type = struct.unpack(">IIBB", data[16:26])
    channels = _CHANNELS.get(colour_type)
    if channels not in (3, 4) or bit_depth != 8 or not 0 < width <= 1 << 16:
        return None
    row_bytes = width * channels
    inflater = zlib.decompressobj()
    raw = b""
    pos = 8
    while pos + 8 <= len(data) and len(raw) < row_bytes + 1:
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        if kind == b"IEND":
            break
        if kind == b"IDAT":
            try:
                raw += inflater.decompress(data[pos + 8:pos + 8 + length], row_bytes + 1 - len(raw))
            except zlib.error:
                return None
        pos += 12 + length
    if len(raw) < row_bytes + 1:
        return None
    filter_type, row = raw[0], bytearray(raw[1:row_bytes + 1])
    if filter_type in (1, 3, 4):  # Sub / Average / Paeth against an all-zero prior row
        for i in range(channels, row_bytes):
            left = row[i - channels]
            row[i] = (row[i] + (left >> 1 if filter_type == 3 else left)) & 0xFF
    elif filter_type not in (0, 2):
        return None
    if channels == 4:
        row = bytearray(b for i, b in enumerate(row) if i % 4 != 3)
    return bytes(row)


def looks_packed(sample: bytes) -> bool:
    """Whether the start of a segment is a packed one unwrap_segment() would
    open: a TIKTIKTSGZ marker, or a PNG whose first pixels carry the
    TIKTIKPX magic. Works on a partial download (stream probes)."""
    if GZIP_PAYLOAD_MAGIC in sample[:GZIP_MAGIC_SEARCH_BYTES]:
        return True
    row = _first_png_row(sample)
    return row is not None and row.startswith(PIXEL_PAYLOAD_MAGIC)
