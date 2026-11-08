"""Open media playlists whose segment URIs are sealed with a per-token key.

DaddyLive's player (since 2026-11) gets a playlist token *and* a key from
``/api/playlist-token`` (``{"token": ..., "k": ..., "ttl": ...}``). The media
playlist fetched with that token lists each segment as a base64url string
instead of a URL: the segment's absolute URL encrypted with AES-128-CTR under
``k``, with a 16-byte counter block whose last 8 bytes are the segment's media
sequence number (big-endian) and whose first 8 are zero. The player decrypts
the lines before handing the playlist to hls.js, so we do the same.

Keys are remembered per token (the playlist URL's ``t`` query parameter),
like the player's own small token->key map. A playlist is only opened when a
key is known for its token and every line decrypts to an http(s) URL;
anything else is returned unchanged.
"""

import base64
import binascii
import re
import struct
import threading
import urllib.parse
from collections import OrderedDict
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAX_KEYS = 64
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}={0,2}$")
# A sealed line: base64url only, long enough to hold a signed CDN URL.
_SEALED_LINE_RE = re.compile(r"^[A-Za-z0-9_-]{40,4096}$")
_MEDIA_SEQUENCE_RE = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")

_keys: "OrderedDict[str, bytes]" = OrderedDict()
_lock = threading.Lock()


def _b64url(value: str) -> Optional[bytes]:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return None


def remember_key(token: str, key: str) -> bool:
    """Remember the key the token API handed out with `token`. False when
    either is malformed (nothing is stored)."""
    if not isinstance(token, str) or not token or not isinstance(key, str) or not _KEY_RE.match(key):
        return False
    raw = _b64url(key.rstrip("="))
    if raw is None or len(raw) not in (16, 24, 32):
        return False
    with _lock:
        _keys[token] = raw
        _keys.move_to_end(token)
        while len(_keys) > MAX_KEYS:
            _keys.popitem(last=False)
    return True


def key_for_url(url: str) -> Optional[bytes]:
    """The key remembered for the playlist URL's `t` token, if any."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url or "").query)
    token = (query.get("t") or [""])[0]
    if not token:
        return None
    with _lock:
        return _keys.get(token)


def _uri_lines(text: str) -> list:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def looks_sealed(text: str) -> bool:
    """A media playlist whose every URI line is an opaque base64url blob
    (no scheme, path or extension), i.e. one that can't be played as-is."""
    if "#EXTINF" not in text or "#EXT-X-STREAM-INF" in text:
        return False
    lines = _uri_lines(text)
    return bool(lines) and all(_SEALED_LINE_RE.match(line) for line in lines)


def _decrypt_line(key: bytes, sequence: int, line: str) -> Optional[str]:
    data = _b64url(line)
    if not data:
        return None
    counter = b"\x00" * 8 + struct.pack(">Q", sequence & 0xFFFFFFFFFFFFFFFF)
    decryptor = Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    try:
        url = plain.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or any(c in url for c in "\r\n\t "):
        return None
    return url


def unseal_playlist(text: str, key: bytes) -> Optional[str]:
    """The playlist with each sealed URI line replaced by its URL, or None
    when it isn't sealed or any line fails to open with `key`."""
    if not looks_sealed(text):
        return None
    sequence = 0
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            match = _MEDIA_SEQUENCE_RE.match(line)
            if match:
                sequence = int(match.group(1))
            out.append(line)
            continue
        url = _decrypt_line(key, sequence, line)
        if url is None:
            return None
        out.append(url)
        sequence += 1
    return "\n".join(out) + "\n"


def open_playlist(text: str, url: str) -> str:
    """`text` with its segment URIs opened when it is sealed and a key is
    known for `url`'s token; otherwise `text` unchanged."""
    if not looks_sealed(text):
        return text
    key = key_for_url(url)
    if key is None:
        return text
    return unseal_playlist(text, key) or text


def clear_keys() -> None:
    """Forget every key (tests)."""
    with _lock:
        _keys.clear()
