"""Lookahead transcription: read the episode's HLS audio ahead of the player.

Works in windows of ~45 s starting at the playhead. Each window is transcribed
with word timestamps; lines that end well inside the window are committed
(stored in video time and sent to the overlay), the tail is redone at the
start of the next window so sentences are never cut in half.

Coverage (which video ranges are done, silences included) is saved per
episode, so rewatching costs nothing.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Callable

import numpy as np

from .hls import SR, HlsClient, HlsError, MediaPlaylist, decode_audio
from .store import Store
from .transcriber import Engine, is_hallucination

log = logging.getLogger(__name__)

# Bump when the transcription recipe improves: saved episodes get redone.
LOOKAHEAD_VERSION = 2
WINDOW_S = 45.0
TAIL_S = 4.0  # redo the last seconds of a window in the next one
MERGE_GAP_S = 0.3
JUMP_MARGIN_S = 20.0  # playhead this far from the work area = user seeked


SENTENCE_END = (".", "?", "!", "…", '."', '?"', '!"')
PAUSE_BREAK_S = 0.7
SOFT_MAX_S, HARD_MAX_S = 5.5, 8.0
SOFT_MAX_CHARS = 84


def split_lines(words: list[dict]) -> list[list[dict]]:
    """Cuts Whisper's (often 20-30 s long) segments into caption-sized lines.

    Breaks at sentence ends and pauses; long sentences break at a comma once
    they get long, or anywhere once they get very long.
    """
    lines: list[list[dict]] = []
    cur: list[dict] = []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        dur = w["e"] - cur[0]["s"]
        chars = sum(len(x["w"]) + 1 for x in cur)
        gap = (nxt["s"] - w["e"]) if nxt else 0.0
        if (
            nxt is None
            or w["w"].endswith(SENTENCE_END)
            or gap >= PAUSE_BREAK_S
            or ((dur >= SOFT_MAX_S or chars >= SOFT_MAX_CHARS) and w["w"].endswith((",", ";", ":")))
            or dur >= HARD_MAX_S
        ):
            lines.append(cur)
            cur = []
    return lines


def _merge(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for s, e in sorted(ranges):
        if out and s <= out[-1][1] + MERGE_GAP_S:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


class Lookahead:
    def __init__(
        self,
        engine: Engine,
        store: Store,
        episode: str,
        url: str,
        headers: dict[str, str],
        *,
        text: str | None = None,
        on_lines: Callable[[list[dict]], None],
        on_status: Callable[[dict], None],
        playhead: Callable[[], float],  # in playlist time
    ) -> None:
        self.engine = engine
        self.store = store
        self.episode = episode
        self.url = url
        self.text = text
        self.client = HlsClient(headers)
        self.on_lines = on_lines
        self.on_status = on_status
        self.playhead = playhead

        self.state = "starting"
        self.message: str | None = None
        self.duration = 0.0
        self.language: str | None = None
        self._covered = _merge(store.load_coverage(episode))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._audio_cache: OrderedDict[int, np.ndarray] = OrderedDict()
        self._audio_lock = threading.Lock()
        self.playlist: MediaPlaylist | None = None
        # Transcripts made by an older version of this code are redone.
        self.was_reset = store.lookahead_version(episode) < LOOKAHEAD_VERSION
        if self.was_reset:
            store.reset_lookahead(episode, LOOKAHEAD_VERSION)
            self._covered = []
        self._thread = threading.Thread(target=self._run, name="lookahead", daemon=True)
        self._thread.start()

    # ---- public ------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    def fail(self, message: str) -> None:
        self._stop.set()
        self.state, self.message = "error", message

    @property
    def failed(self) -> bool:
        return self.state in ("error", "not-english")

    def covers(self, start: float, end: float) -> bool:
        with self._lock:
            return any(s <= start + 0.05 and end <= e + 0.05 for s, e in self._covered)

    def status(self) -> dict:
        with self._lock:
            done = sum(e - s for s, e in self._covered)
            ranges = [(round(s, 1), round(e, 1)) for s, e in self._covered]
        return {
            "type": "lookahead",
            "state": self.state,
            "message": self.message,
            "duration": round(self.duration, 1),
            "done": round(min(done, self.duration or done), 1),
            "covered": ranges,
        }

    # ---- worker ----------------------------------------------------------------
    def _set(self, state: str, message: str | None = None) -> None:
        self.state, self.message = state, message
        self.on_status(self.status())

    def _run(self) -> None:
        self.engine.ready.wait()
        try:
            playlist = self.client.load(self.url, text=self.text)
        except (HlsError, ValueError) as exc:
            log.warning("lookahead: %s", exc)
            self._set("error", str(exc))
            return
        self.duration = playlist.duration
        self.playlist = playlist
        log.info("lookahead: %d segments, %.0f s (%s)", len(playlist.segments), self.duration, self.url[:80])
        self._set("running")

        while not self._stop.is_set():
            start = self._next_start()
            if start is None:
                self._set("done")
                return
            try:
                self._window(playlist, start)
            except HlsError as exc:
                log.warning("lookahead: %s", exc)
                self._set("error", str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                log.exception("lookahead window failed")
                self._set("error", f"erro interno: {exc}")
                return
            if self.state == "not-english":
                return

    def _uncovered_from(self, t: float) -> float | None:
        with self._lock:
            for s, e in self._covered:
                if s <= t + 0.05 < e:
                    t = e
            return t if t < self.duration - 0.5 else None

    def _next_start(self) -> float | None:
        """First uncovered time at/after the playhead, else from the beginning."""
        t = self._uncovered_from(max(0.0, self.playhead() - 1.0))
        if t is None:
            t = self._uncovered_from(0.0)
        return t

    def _segment_audio(self, playlist: MediaPlaylist, index: int) -> np.ndarray:
        with self._audio_lock:
            cached = self._audio_cache.get(index)
            if cached is not None:
                self._audio_cache.move_to_end(index)
                return cached
        seg = playlist.segments[index]
        audio = decode_audio(self.client.segment_bytes(seg))
        # Pin the audio to the playlist timeline so errors never accumulate.
        want = int(round(seg.duration * SR))
        audio = audio[:want] if len(audio) >= want else np.pad(audio, (0, want - len(audio)))
        with self._audio_lock:
            self._audio_cache[index] = audio
            while len(self._audio_cache) > 24:
                self._audio_cache.popitem(last=False)
        return audio

    def audio_between(self, start: float, end: float) -> tuple[np.ndarray, float] | None:
        """Playlist audio covering [start, end] (clamped); returns (audio, its start time)."""
        playlist = self.playlist
        if playlist is None:
            return None
        start, end = max(0.0, start), min(end, playlist.duration)
        if end - start < 1.0:
            return None
        first, last = playlist.index_at(start), playlist.index_at(end - 0.01)
        parts = [self._segment_audio(playlist, i) for i in range(first, last + 1)]
        return np.concatenate(parts), playlist.segments[first].start

    @staticmethod
    def _lines_from(segments, offset: float) -> list[tuple[float, float, str, list[dict]]]:
        out: list[tuple[float, float, str, list[dict]]] = []
        for seg in segments:
            if is_hallucination(seg.text.strip()):
                continue
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                continue
            if seg.compression_ratio > 2.4:
                continue  # still repetitive after the temperature fallback
            words = [
                {"w": w.word.strip(), "s": round(offset + w.start, 2), "e": round(offset + w.end, 2)}
                for w in (seg.words or [])
                if w.word.strip()
            ]
            for group in split_lines(words) if words else []:
                text = " ".join(w["w"] for w in group)
                # A lone word without punctuation ("The", "Is") is a cut-off fragment;
                # real one-word lines ("Interesting.", "No!") end with punctuation.
                if len(group) == 1 and not text.endswith(SENTENCE_END + (",",)):
                    continue
                if not is_hallucination(text):
                    out.append((group[0]["s"], group[-1]["e"], text, group))
        return out

    @staticmethod
    def _overlaps_any(c: tuple, others: list[tuple]) -> bool:
        return any(min(c[1], o[1]) - max(c[0], o[0]) > 0.3 * (c[1] - c[0]) for o in others)

    @staticmethod
    def _uncaptioned_speech(audio: np.ndarray, lines: list[tuple], offset: float) -> list[tuple[float, float]]:
        """Speech regions (sensitive VAD) that no caption line covers, merged."""
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        regions = get_speech_timestamps(
            audio,
            VadOptions(threshold=0.3, min_speech_duration_ms=300, min_silence_duration_ms=400, speech_pad_ms=100),
        )
        gaps: list[tuple[float, float]] = []
        for r in regions:
            s, e = offset + r["start"] / SR, offset + r["end"] / SR
            covered = sum(max(0.0, min(e, l[1] + 0.3) - max(s, l[0] - 0.3)) for l in lines)
            if covered >= 0.5 * (e - s) or e - s < 0.4:
                continue
            if gaps and s - gaps[-1][1] < 0.6 and e - gaps[-1][0] < 15.0:
                gaps[-1] = (gaps[-1][0], e)
            else:
                gaps.append((s, e))
        return gaps

    def _window(self, playlist: MediaPlaylist, start: float) -> None:
        first = playlist.index_at(start)
        win_start = playlist.segments[first].start
        parts: list[np.ndarray] = []
        i = first
        while i < len(playlist.segments) and (i == first or playlist.segments[i].end - win_start <= WINDOW_S):
            if self._stop.is_set():
                return
            # The user seeked into a part nobody has transcribed and that this
            # window won't reach: drop the window and start over there.
            head = self.playhead()
            near = win_start - 2.0 <= head <= playlist.segments[i].end + JUMP_MARGIN_S
            if not near and not self.covers(head, min(head + 2.0, self.duration)):
                log.info("lookahead: playhead jumped to %.0f s, restarting there", head)
                return
            parts.append(self._segment_audio(playlist, i))
            i += 1
        audio = np.concatenate(parts)
        win_end = playlist.segments[i - 1].end
        is_last = i >= len(playlist.segments)

        segments, info = self.engine.transcribe_window(audio, language=self.language)
        if self.language is None:
            if info.language != "en" and info.language_probability > 0.5 and segments:
                log.info("lookahead: audio is %s, stopping", info.language)
                self._set("not-english", info.language)
                return
            self.language = "en"

        # Caption-sized lines, in playlist time.
        candidates = self._lines_from(segments, win_start)
        # Second pass: speech the window pass left without a caption (shouting
        # over music and effects, mostly) is transcribed again on its own.
        bound = win_end if is_last else win_end - TAIL_S  # the tail is redone next window anyway
        gaps = [g for g in self._uncaptioned_speech(audio, candidates, win_start) if g[1] > start + 0.1 and g[0] < bound]
        for g_start, g_end in gaps:
            a = int(max(0.0, g_start - win_start - 0.3) * SR)
            b = int(min(len(audio) / SR, g_end - win_start + 0.3) * SR)
            clip_start = win_start + a / SR
            clip_segments, _ = self.engine.transcribe_clip(audio[a:b], language=self.language)
            extra = [c for c in self._lines_from(clip_segments, clip_start) if not self._overlaps_any(c, candidates)]
            raw = [f"{s.text.strip()} (ns {s.no_speech_prob:.2f}, lp {s.avg_logprob:.2f}, cr {s.compression_ratio:.1f})" for s in clip_segments]
            log.info("lookahead: second pass %.1f–%.1f s heard %r, kept %r", g_start, g_end, raw, [c[2] for c in extra])
            candidates.extend(extra)
        candidates.sort(key=lambda c: c[0])

        commit_until = win_end if is_last else win_end - TAIL_S
        lines: list[dict] = []
        for vs, ve, text, words in candidates:
            if ve <= start + 0.1:
                continue  # committed by the previous window
            if ve > commit_until:
                # Unfinished at the window's tail: redo it next time.
                commit_until = min(commit_until, vs)
                break
            row_id = self.store.insert_line(self.episode, vs, ve, text, None, words, source="look")
            lines.append({"id": f"c{row_id}", "vs": vs, "ve": ve, "en": text, "pt": None, "words": words})

        commit_until = max(commit_until, start + 0.5)  # always make progress
        with self._lock:
            self._covered = _merge(self._covered + [(start, commit_until)])
            covered = list(self._covered)
        self.store.save_coverage(self.episode, covered)
        if lines:
            self.on_lines(lines)
        log.info("lookahead: %.0f–%.0f s, %d lines", start, commit_until, len(lines))
        self.on_status(self.status())
        time.sleep(0)  # let other threads (live captions) grab the GPU
