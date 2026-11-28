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
import re
import threading
import time
from collections import OrderedDict
from typing import Callable

import numpy as np

from .hls import SR, HlsClient, HlsError, MediaPlaylist, decode_audio
from .store import Store
from .transcriber import Engine, is_hallucination, normalise

log = logging.getLogger(__name__)

# Bump when the transcription recipe improves: saved episodes get redone.
LOOKAHEAD_VERSION = 4
WINDOW_S = 45.0
TAIL_S = 4.0  # redo the last seconds of a window in the next one
MERGE_GAP_S = 0.3
JUMP_MARGIN_S = 20.0  # playhead this far from the work area = user seeked
# Second pass over stretches left without captions: short clips, kept only
# when they sound like the episode's language and decode confidently.
GAP_MIN_S, CLIP_S, CLIP_STEP_S = 1.2, 10.0, 7.0
OTHER_LANG_MAX_P = 0.5  # a clip that is clearly another language (a song) is skipped
SILENT_DBFS = -45.0  # a blind clip this quiet has nothing to say
# What Whisper says over silence or noise when it has nothing to transcribe.
STOCK_PHRASES = (
    "we ll be right back", "i ll be right back", "be right back", "see you next time",
    "we ll see you next time", "see you in the next", "thanks for listening",
)
# Bare grunts: in a clip of fight noise they are usually just that, noise.
INTERJECTIONS = {
    "hmm", "hm", "mm", "huh", "uh", "um", "ah", "oh", "eh", "ha", "oop", "hmph", "heh", "hah", "ugh", "gah", "argh",
}
CLIP_MIN_LINE_S = 0.3  # a clip line shorter than this is a click Whisper put words on
# Confidence of a clip's line = mean probability of its words. Whisper's
# avg_logprob is shared by every line of a clip, so one scream drags a clear
# line down with it ("YAAAHHH! / Wait! Time out!").
CLIP_MIN_WORD_P = 0.6
CLIP_MIN_WORD_P_IF_EN = 0.4  # ...when the clip itself clearly sounds English
CLIP_EN_P = 0.7
CLIP_FLOOR_LOGPROB = -1.6
SCREAM = re.compile(r"([a-z])\1\1", re.IGNORECASE)  # "YAAAHHH", "Arrraa"
NON_LATIN = re.compile(r"[぀-ヿ㐀-鿿가-힯]")



def word_p(seg) -> float:
    """Mean probability of a segment's words: how sure Whisper is of this line."""
    probs = [w.probability for w in (seg.words or []) if w.word.strip()]
    return sum(probs) / len(probs) if probs else 0.0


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
        language_hint: Callable[[], str | None] = lambda: None,  # decided by live captions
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
        self.language_hint = language_hint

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
        target = self.language_hint() or "en"
        if target != "en":
            self._set("not-english", target)
            return
        try:
            playlist = self._pick_track(target)
        except (HlsError, ValueError) as exc:
            log.warning("lookahead: %s", exc)
            self._set("error", str(exc))
            return
        if playlist is None:
            return  # no track in the tab's language
        self.language = target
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

    def _pick_track(self, target: str) -> MediaPlaylist | None:
        """The audio track spoken in `target`: streams often carry the dub and
        the original side by side, and labels can't be trusted, so listen."""
        tracks = self.client.tracks(self.url, self.text, target)
        best: tuple[float, MediaPlaylist, str] | None = None
        for url, text, label in tracks:
            if self._stop.is_set():
                return None
            try:
                playlist = self.client.load_media(url, text)
                sample = self._speech_sample(playlist)
            except HlsError as exc:
                log.warning("lookahead: track %s unreadable: %s", label, exc)
                continue
            probs = self.engine.language_probs(sample) if sample is not None else {}
            p = probs.get(target, 0.0) if probs else 0.5
            heard = max(probs, key=probs.get) if probs else "?"
            log.info("lookahead: track %r sounds %s (%s %.2f)", label, heard, target, p)
            if best is None or p > best[0]:
                best = (p, playlist, heard)
            if p >= 0.8:
                break
        if best is None:
            raise HlsError("nenhuma faixa de áudio do stream pôde ser lida")
        if best[0] < 0.3:
            log.warning("lookahead: no %s track (best sounds %s), live captions only", target, best[2])
            self.fail(f"o áudio do stream está em outro idioma ({best[2]})")
            self.on_status(self.status())
            return None
        return best[1]

    def _speech_sample(self, playlist: MediaPlaylist) -> np.ndarray | None:
        """~40 s from where the user is (past the opening song otherwise)."""
        t = self.playhead()
        if t < 5.0:
            t = 150.0
        t = max(0.0, min(t, playlist.duration - 40.0))
        first, last = playlist.index_at(t), playlist.index_at(min(playlist.duration - 0.01, t + 40.0))
        parts = [decode_audio(self.client.segment_bytes(playlist.segments[i])) for i in range(first, last + 1)]
        return np.concatenate(parts) if parts else None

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
    def _lines_from(
        segments, offset: float, *, strict: bool = False, en_p: float = 0.0
    ) -> list[tuple[float, float, str, list[dict]]]:
        """Caption lines from Whisper segments. `strict` is for short clips of
        fight noise and music, where Whisper guesses: only confident lines."""
        out: list[tuple[float, float, str, list[dict]]] = []
        texts = [normalise(seg.text) for seg in segments]
        for seg, norm in zip(segments, texts):
            if is_hallucination(seg.text.strip()) or not norm:
                continue
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                continue
            if norm in STOCK_PHRASES or NON_LATIN.search(seg.text):
                continue  # Whisper's filler for noise; a Japanese song
            if texts.count(norm) >= (2 if strict else 3):
                continue  # the same words looping ("Hmm? Hmm? Hmm?"), or a chorus
            if strict:
                if seg.no_speech_prob > 0.5 or seg.avg_logprob < CLIP_FLOOR_LOGPROB:
                    continue
                tokens = norm.split()
                if all(t in INTERJECTIONS for t in tokens) or (len(tokens) == 1 and SCREAM.search(norm)):
                    continue  # grunts and screams
                if word_p(seg) < (CLIP_MIN_WORD_P_IF_EN if en_p >= CLIP_EN_P else CLIP_MIN_WORD_P):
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
                if strict and group[-1]["e"] - group[0]["s"] < CLIP_MIN_LINE_S:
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

    @staticmethod
    def _uncaptioned(lines: list[tuple], start: float, end: float) -> list[tuple[float, float]]:
        """Stretches of [start, end] that no caption line covers.

        Not just where a voice detector hears speech: shouting over aura and
        music often doesn't register as speech at all.
        """
        gaps: list[tuple[float, float]] = []
        t = start
        for vs, ve, *_ in sorted(lines, key=lambda l: l[0]):
            if vs - 0.3 > t:
                gaps.append((t, min(vs - 0.3, end)))
            t = max(t, ve + 0.3)
        if t < end:
            gaps.append((t, end))
        return [(s, e) for s, e in gaps if e - s >= GAP_MIN_S]

    @staticmethod
    def _clips(start: float, end: float) -> list[tuple[float, float]]:
        if end - start <= CLIP_S:
            return [(start, end)]
        out, t = [], start
        while t < end:
            out.append((t, min(t + CLIP_S, end)))
            if t + CLIP_S >= end:
                break
            t += CLIP_STEP_S
        return out

    def _clip_pass(
        self, audio: np.ndarray, win_start: float, c_start: float, c_end: float, start: float, candidates: list, *, strict: bool
    ) -> None:
        a = int(max(0.0, c_start - win_start - 0.3) * SR)
        b = int(min(len(audio) / SR, c_end - win_start + 0.3) * SR)
        if b - a < int(0.5 * SR):
            return
        clip, clip_start = audio[a:b], win_start + a / SR
        target = self.language or "en"
        target_p = 0.0
        if strict:
            if 10 * np.log10(float(np.mean(clip.astype(np.float64) ** 2)) + 1e-12) < SILENT_DBFS:
                return
            probs = self.engine.language_probs(clip, vad=False)
            top = max(probs, key=probs.get) if probs else target
            if top != target and probs[top] > OTHER_LANG_MAX_P:
                log.info("lookahead: clip %.1f–%.1f s sounds %s (%.2f), skipped", c_start, c_end, top, probs[top])
                return  # a song or speech in another language
            target_p = probs.get(target, 0.0)
        clip_segments, _ = self.engine.transcribe_clip(clip, language=self.language)
        extra = [
            c
            for c in self._lines_from(clip_segments, clip_start, strict=strict, en_p=target_p)
            if not self._overlaps_any(c, candidates) and c[1] > start + 0.1
        ]
        if clip_segments:
            raw = [f"{s.text.strip()} ({word_p(s):.2f})" for s in clip_segments]
            log.info(
                "lookahead: second pass%s %.1f–%.1f s (%s %.2f) heard %r, kept %r",
                " (strict)" if strict else "", c_start, c_end, target, target_p, raw, [c[2] for c in extra],
            )
        candidates.extend(extra)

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

        segments, _ = self.engine.transcribe_window(audio, language=self.language)

        # Caption-sized lines, in playlist time.
        candidates = self._lines_from(segments, win_start)
        # Second pass: what the window pass left without a caption (shouting
        # over music and effects, mostly) is transcribed again in short clips,
        # where Whisper hears much better. First where a voice detector hears
        # speech, then, more strictly, everywhere else (it misses shouts).
        bound = win_end if is_last else win_end - TAIL_S  # the tail is redone next window anyway
        lo = max(win_start, start - 0.3)
        spans = [(g, False) for g in self._uncaptioned_speech(audio, candidates, win_start) if g[1] > lo and g[0] < bound]
        for (g_start, g_end), strict in spans:
            self._clip_pass(audio, win_start, g_start, g_end, start, candidates, strict=strict)
        for g_start, g_end in self._uncaptioned(candidates, lo, bound):
            for c_start, c_end in self._clips(g_start, g_end):
                if self._stop.is_set():
                    return
                self._clip_pass(audio, win_start, c_start, c_end, start, candidates, strict=True)
        candidates.sort(key=lambda c: c[0])

        commit_until = win_end if is_last else win_end - TAIL_S
        lines: list[dict] = []
        for vs, ve, text, words in candidates:
            if ve <= start + 0.1:
                continue  # committed by the previous window
            if vs < start - 0.1:
                # Straddles the previous window's end: its first words were
                # already committed there, keep only the rest.
                words = [w for w in words if w["s"] >= start - 0.1]
                text = " ".join(w["w"] for w in words)
                if not words or (len(words) == 1 and not text.endswith(SENTENCE_END + (",",))):
                    continue
                vs = words[0]["s"]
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
