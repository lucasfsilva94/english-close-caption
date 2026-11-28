"""Minimal HLS client: playlists, segments (incl. AES-128) and audio decoding.

Used by the lookahead transcriber to read the episode's audio ahead of the
player. Requests carry the same headers the browser used (Referer, Origin,
Cookie...), which the extension captured from the player's own request.
"""

from __future__ import annotations

import io
import ipaddress
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import numpy as np

log = logging.getLogger(__name__)

TIMEOUT_S = 20
SR = 16000
# Headers worth replaying; everything else is left to urllib.
FORWARD_HEADERS = {"referer", "origin", "user-agent", "cookie", "accept-language"}
# How audio renditions tend to be labelled (LANGUAGE / NAME attributes).
LANGUAGE_WORDS = {
    "en": ("en", "eng", "english", "dub", "ingl"),
    "ja": ("ja", "jp", "jpn", "japan", "sub", "japon"),
}


class HlsError(Exception):
    pass


@dataclass
class Key:
    method: str
    uri: str | None
    iv: bytes | None


@dataclass
class Segment:
    index: int
    uri: str
    start: float
    duration: float
    sequence: int
    key: Key | None = None
    init_uri: str | None = None  # fMP4 EXT-X-MAP

    @property
    def end(self) -> float:
        return self.start + self.duration


@dataclass
class MediaPlaylist:
    url: str
    segments: list[Segment] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.segments[-1].end if self.segments else 0.0

    def index_at(self, t: float) -> int:
        for seg in self.segments:
            if seg.start <= t < seg.end:
                return seg.index
        return len(self.segments) - 1 if t >= self.duration else 0


def _check_public(url: str) -> None:
    """Stream URLs come from web pages: never let them point at this machine or the LAN."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise HlsError(f"esquema não permitido: {parts.scheme}")
    if os.environ.get("ECC_ALLOW_PRIVATE") == "1":  # local tests
        return
    host = (parts.hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise HlsError("endereço local não permitido")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # a name: fine
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified:
        raise HlsError("endereço local não permitido")


_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _attrs(line: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR.findall(line.split(":", 1)[1] if ":" in line else "")}


class HlsClient:
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers = {k: v for k, v in (headers or {}).items() if k.lower() in FORWARD_HEADERS}
        self._keys: dict[str, bytes] = {}

    # ---- HTTP ----------------------------------------------------------------
    def get(self, url: str) -> bytes:
        _check_public(url)
        req = urllib.request.Request(url, headers=self.headers)
        last: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 - URL from the player
                    return resp.read()
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code in (401, 403, 404, 410):
                    break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last = exc
            time.sleep(1.0 + attempt)
        raise HlsError(f"falha ao baixar {url[:80]}…: {last}")

    # ---- playlists -------------------------------------------------------------
    def load(self, url: str, text: str | None = None) -> MediaPlaylist:
        """Loads a master or media playlist and returns the media playlist to read.

        `text` is the playlist itself when the page built it in memory; `url`
        is then only the base for relative links.
        """
        if text is None:
            text = self.get(url).decode("utf-8-sig", errors="replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise HlsError("não é uma playlist HLS")
        if "#EXT-X-STREAM-INF" in text or ("#EXT-X-MEDIA:" in text and "#EXTINF" not in text):
            first_url, _, _ = self.tracks(url, text)[0]
            return self.load(first_url)
        playlist = self._parse_media(url, text)
        if not playlist.segments:
            raise HlsError("playlist sem segmentos")
        return playlist

    def tracks(self, url: str, text: str | None = None, language: str = "en") -> list[tuple[str, str | None, str]]:
        """Media playlists that may carry the episode's audio, likeliest first.

        Returns (url, text, label); text is set only for an in-memory media
        playlist. A master playlist can list several audio renditions (dub and
        original): the one labelled `language` comes first, then the default.
        """
        if text is None:
            text = self.get(url).decode("utf-8-sig", errors="replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise HlsError("não é uma playlist HLS")
        if not ("#EXT-X-STREAM-INF" in text or ("#EXT-X-MEDIA:" in text and "#EXTINF" not in text)):
            return [(url, text, "única")]
        words = LANGUAGE_WORDS.get(language, (language,))
        renditions: list[tuple[int, str, str]] = []
        for line in text.splitlines():
            if line.startswith("#EXT-X-MEDIA:"):
                a = _attrs(line)
                if a.get("TYPE") != "AUDIO" or not a.get("URI"):
                    continue
                label = " ".join(v for v in (a.get("LANGUAGE"), a.get("NAME")) if v) or "?"
                tokens = re.split(r"[^a-z]+", label.lower())
                named = any(t == w or (len(w) > 3 and t.startswith(w)) for t in tokens for w in words)
                rank = 0 if named else 1 if a.get("DEFAULT", "").upper() == "YES" else 2
                renditions.append((rank, urljoin(url, a["URI"]), label))
        out: list[tuple[str, str | None, str]] = [(u, None, label) for _, u, label in sorted(renditions, key=lambda r: r[0])]
        try:
            # Muxed audio in the cheapest video variant, as a last resort.
            out.append((self._pick_variant(url, text), None, "vídeo"))
        except HlsError:
            pass
        if not out:
            raise HlsError("playlist master sem variantes")
        return out

    def load_media(self, url: str, text: str | None = None) -> MediaPlaylist:
        if text is None:
            text = self.get(url).decode("utf-8-sig", errors="replace")
        if "#EXT-X-STREAM-INF" in text:
            return self.load(url, text)
        playlist = self._parse_media(url, text)
        if not playlist.segments:
            raise HlsError("playlist sem segmentos")
        return playlist

    @staticmethod
    def _pick_variant(base: str, text: str) -> str:
        lines = text.splitlines()
        variants: list[tuple[int, str]] = []
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF"):
                bw = int(_attrs(line).get("BANDWIDTH", "0") or 0)
                for nxt in lines[i + 1 :]:
                    if nxt.strip() and not nxt.startswith("#"):
                        variants.append((bw, urljoin(base, nxt.strip())))
                        break
        if not variants:
            raise HlsError("playlist master sem variantes")
        return min(variants)[1]  # lowest bandwidth: same audio, less video

    @staticmethod
    def _parse_media(url: str, text: str) -> MediaPlaylist:
        playlist = MediaPlaylist(url)
        seq = 0
        key: Key | None = None
        init_uri: str | None = None
        duration: float | None = None
        t = 0.0
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                seq = int(line.split(":", 1)[1])
            elif line.startswith("#EXT-X-KEY:"):
                a = _attrs(line)
                method = a.get("METHOD", "NONE")
                iv = bytes.fromhex(a["IV"][2:].zfill(32)) if a.get("IV", "").lower().startswith("0x") else None
                key = None if method == "NONE" else Key(method, urljoin(url, a["URI"]) if a.get("URI") else None, iv)
            elif line.startswith("#EXT-X-MAP:"):
                a = _attrs(line)
                init_uri = urljoin(url, a["URI"]) if a.get("URI") else None
            elif line.startswith("#EXTINF:"):
                duration = float(line.split(":", 1)[1].split(",", 1)[0])
            elif not line.startswith("#") and duration is not None:
                playlist.segments.append(
                    Segment(len(playlist.segments), urljoin(url, line), t, duration, seq, key, init_uri)
                )
                t += duration
                seq += 1
                duration = None
        return playlist

    # ---- segments ----------------------------------------------------------------
    def segment_bytes(self, seg: Segment) -> bytes:
        data = self.get(seg.uri)
        if seg.key is not None:
            data = self._decrypt(seg, data)
        if seg.init_uri:
            data = self.get_cached(seg.init_uri) + data
        return data

    def get_cached(self, url: str) -> bytes:
        if url not in self._keys:
            self._keys[url] = self.get(url)
        return self._keys[url]

    def _decrypt(self, seg: Segment, data: bytes) -> bytes:
        assert seg.key is not None
        if seg.key.method != "AES-128" or not seg.key.uri:
            raise HlsError(f"criptografia não suportada: {seg.key.method}")
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = self.get_cached(seg.key.uri)
        iv = seg.key.iv or seg.sequence.to_bytes(16, "big")
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(data) + decryptor.finalize()
        try:
            unpadder = padding.PKCS7(128).unpadder()
            return unpadder.update(plain) + unpadder.finalize()
        except ValueError:
            return plain


def _strip_disguise(data: bytes) -> bytes:
    """Some hosts prepend a fake image header to MPEG-TS segments; skip to the TS sync."""
    if data[:1] == b"\x47":
        return data
    limit = min(len(data) - 377, 64 * 1024)
    for i in range(max(0, limit)):
        if data[i] == 0x47 and data[i + 188] == 0x47 and data[i + 376] == 0x47:
            return data[i:]
    return data


def decode_audio(data: bytes) -> np.ndarray:
    """Decodes one segment's audio to 16 kHz mono float32."""
    import av

    data = _strip_disguise(data)
    fmt = "mpegts" if data[:1] == b"\x47" else None
    chunks: list[np.ndarray] = []
    with av.open(io.BytesIO(data), format=fmt) as container:
        if not container.streams.audio:
            raise HlsError("segmento sem áudio")
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SR)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, np.float32)
