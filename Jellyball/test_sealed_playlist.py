"""Media playlists whose segment URIs are sealed with a per-token key
(sealed_playlist), and where the session, probe and DaddyLive provider use it.
Playlists, keys and tokens are synthetic; hosts are *.example.test."""

import base64
import gzip
import json
import random
import socket
import struct
import unittest
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import scrapers  # noqa: F401  (loads the plugins before the provider import)
import sealed_playlist
from hls_session import ChannelSession, SourceSpec
from network_safety import clear_dns_cache
from plugins.builtin.daddylive.provider import DaddyLiveScraper, _is_token_api_response, _remember_token_key
from stream_extractor import verify_stream_live
from test_fixtures_contract import _public_getaddrinfo
from test_hls_session import Harness, fast_config, make_ts_segment
from test_segment_unwrap import pack_png

KEY = bytes(range(16))
KEY_TEXT = base64.urlsafe_b64encode(KEY).decode().rstrip("=")
TOKEN = "1700000000.0123456789abcdef"
PLAYLIST_URL = f"https://edge.example.test/premium44/index.m3u8?t={TOKEN}"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def seal(url: str, sequence: int, key: bytes = KEY) -> str:
    counter = b"\x00" * 8 + struct.pack(">Q", sequence)
    encryptor = Cipher(algorithms.AES(key), modes.CTR(counter)).encryptor()
    return b64url(encryptor.update(url.encode()) + encryptor.finalize())


def segment_url(n: int) -> str:
    return f"https://cdn.example.test/obj/{n:032x}~tplv-image.image?x-expires=1700000600&x-signature=sig{n}%2Babc"


def sealed_text(first: int, count: int, key: bytes = KEY) -> str:
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:7", "#EXT-X-VERSION:3", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for n in range(first, first + count):
        lines += ["#EXTINF:6.139,", seal(segment_url(n), n, key)]
    return "\n".join(lines) + "\n"


class SealedPlaylistTests(unittest.TestCase):
    def setUp(self):
        sealed_playlist.clear_keys()
        self.addCleanup(sealed_playlist.clear_keys)

    def test_opens_each_line_with_its_media_sequence_counter(self):
        opened = sealed_playlist.unseal_playlist(sealed_text(101644, 6), KEY)
        uris = [line for line in opened.splitlines() if not line.startswith("#")]
        self.assertEqual(uris, [segment_url(n) for n in range(101644, 101650)])
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:101644", opened)
        self.assertEqual(opened.count("#EXTINF:6.139,"), 6)

    def test_wrong_key_or_counter_is_refused(self):
        self.assertIsNone(sealed_playlist.unseal_playlist(sealed_text(10, 3), bytes(16)))
        shifted = sealed_text(10, 3).replace("#EXT-X-MEDIA-SEQUENCE:10", "#EXT-X-MEDIA-SEQUENCE:11")
        self.assertIsNone(sealed_playlist.unseal_playlist(shifted, KEY))

    def test_ordinary_playlists_are_not_sealed(self):
        plain = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:6.0,\nseg1.ts\n#EXTINF:6.0,\nhttps://cdn.example.test/seg2.ts\n"
        master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n" + "A" * 80 + "\n"
        for text in (plain, master, "", "#EXTM3U\n"):
            with self.subTest(text=text[:30]):
                self.assertFalse(sealed_playlist.looks_sealed(text))
                self.assertEqual(sealed_playlist.open_playlist(text, PLAYLIST_URL), text)
        self.assertTrue(sealed_playlist.looks_sealed(sealed_text(1, 2)))

    def test_keys_are_looked_up_by_the_urls_token(self):
        text = sealed_text(5, 2)
        self.assertEqual(sealed_playlist.open_playlist(text, PLAYLIST_URL), text)  # no key yet
        self.assertTrue(sealed_playlist.remember_key(TOKEN, KEY_TEXT))
        self.assertIn(segment_url(5), sealed_playlist.open_playlist(text, PLAYLIST_URL))
        other = PLAYLIST_URL.replace(TOKEN, "1700000100.other")
        self.assertEqual(sealed_playlist.open_playlist(text, other), text)

    def test_malformed_keys_are_not_remembered(self):
        for token, key in (("", KEY_TEXT), (TOKEN, ""), (TOKEN, "not a key!"), (TOKEN, b64url(b"short")), (TOKEN, None)):
            with self.subTest(key=key):
                self.assertFalse(sealed_playlist.remember_key(token, key))
        self.assertIsNone(sealed_playlist.key_for_url(PLAYLIST_URL))

    def test_key_store_is_bounded(self):
        for i in range(sealed_playlist.MAX_KEYS + 10):
            sealed_playlist.remember_key(f"token{i}", KEY_TEXT)
        self.assertEqual(len(sealed_playlist._keys), sealed_playlist.MAX_KEYS)
        self.assertIsNone(sealed_playlist.key_for_url("https://edge.example.test/x.m3u8?t=token0"))

    def test_lines_that_do_not_open_to_a_url_are_refused(self):
        lines = ["#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:3", "#EXTINF:6,", seal("javascript:alert(1)//" + "x" * 40, 3)]
        self.assertIsNone(sealed_playlist.unseal_playlist("\n".join(lines) + "\n", KEY))


class ProviderKeyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sealed_playlist.clear_keys()
        self.addCleanup(sealed_playlist.clear_keys)
        clear_dns_cache()
        patcher = patch.object(socket, "getaddrinfo", side_effect=_public_getaddrinfo)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(clear_dns_cache)

    def test_token_api_responses_are_recognised(self):
        self.assertTrue(_is_token_api_response(200, "https://edge.example.test/api/playlist-token?slug=premium44"))
        self.assertFalse(_is_token_api_response(403, "https://edge.example.test/api/playlist-token?slug=premium44"))
        self.assertFalse(_is_token_api_response(200, "https://edge.example.test/premium44/index.m3u8"))

    def test_token_body_key_is_remembered(self):
        self.assertEqual(_remember_token_key({"token": TOKEN, "k": KEY_TEXT, "ttl": 120}), TOKEN)
        self.assertEqual(sealed_playlist.key_for_url(PLAYLIST_URL), KEY)
        # A body without a key still yields its token.
        self.assertEqual(_remember_token_key({"token": "1700000001.abcdef01"}), "1700000001.abcdef01")
        self.assertIsNone(_remember_token_key({"k": KEY_TEXT}))

    async def test_renewal_remembers_the_new_tokens_key(self):
        def handler(request):
            return httpx.Response(200, text=json.dumps({"token": TOKEN, "k": KEY_TEXT, "ttl": 120}))

        stream = {"url": "https://edge.example.test/premium44/index.m3u8?t=1600000000.old", "provider": "DaddyLive",
                  "referer": "https://player.example.test/", "origin": "https://player.example.test"}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            renewed = await DaddyLiveScraper().refresh_stream(stream, http_client=client)
        self.assertEqual(renewed, {"url": PLAYLIST_URL})
        self.assertEqual(sealed_playlist.key_for_url(renewed["url"]), KEY)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sealed_playlist.clear_keys()
        self.addCleanup(sealed_playlist.clear_keys)
        self.harness = Harness()
        self.harness.source = SourceSpec(key=("dl",), url=PLAYLIST_URL, label="dl")
        self.harness.set_playlist(PLAYLIST_URL, sealed_text(100, 3))

    async def test_sealed_playlist_segments_are_fetched_and_unpacked(self):
        sealed_playlist.remember_key(TOKEN, KEY_TEXT)
        for n in range(100, 103):
            self.harness.set_response(segment_url(n), pack_png(gzip.compress(make_ts_segment(pts=90000 + n * 9000))),
                                      content_type="image/png")
        session = ChannelSession("chan1", self.harness.hooks(), fast_config())
        await session._poll_once()
        self.assertEqual(len(session.window), 3)
        self.assertEqual(self.harness.incompatibles, [])
        self.assertIn(segment_url(102), self.harness.fetch_calls)

    async def test_sealed_playlist_without_a_key_reads_as_an_expired_token(self):
        session = ChannelSession("chan1", self.harness.hooks(), fast_config(fail_threshold=2))
        await session._poll_once()
        await session._poll_once()
        self.assertEqual(len(session.window), 0)
        self.assertEqual(self.harness.failures[-1][2], "playlist forbidden")
        self.assertEqual(self.harness.fetch_calls, [PLAYLIST_URL, PLAYLIST_URL])


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sealed_playlist.clear_keys()
        self.addCleanup(sealed_playlist.clear_keys)
        clear_dns_cache()
        patcher = patch.object(socket, "getaddrinfo", side_effect=_public_getaddrinfo)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(clear_dns_cache)
        noise = random.Random(7)
        # Incompressible TS, so the PNG is bigger than the probe's 64 KB read.
        self.png = pack_png(gzip.compress(b"".join(b"\x47" + noise.randbytes(187) for _ in range(600))), width=256)
        self.seen = []

    def handler(self, request):
        self.seen.append(str(request.url))
        if request.url.path.endswith(".m3u8"):
            return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"}, text=sealed_text(7, 3))
        if request.url.host == "cdn.example.test":
            start, end = map(int, request.headers["range"].split("=")[1].split("-"))
            return httpx.Response(206, headers={"content-type": "image/png"}, content=self.png[start:end + 1])
        return httpx.Response(404)

    async def test_probe_opens_the_playlist_and_accepts_a_packed_segment(self):
        sealed_playlist.remember_key(TOKEN, KEY_TEXT)
        self.assertGreater(len(self.png), 64 * 1024)  # the probe only sees the start of it
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            self.assertTrue(await verify_stream_live(client, PLAYLIST_URL))
        self.assertEqual(self.seen[-1], segment_url(9))

    async def test_probe_rejects_a_sealed_playlist_it_has_no_key_for(self):
        reject = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            self.assertFalse(await verify_stream_live(client, PLAYLIST_URL, reject=reject))
        self.assertEqual(reject.get("reason"), "sealed_playlist")
        self.assertEqual(len(self.seen), 1)


if __name__ == "__main__":
    unittest.main()
