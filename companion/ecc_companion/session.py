"""One captioned tab: live transcription + translation + per-episode cache.

Three clocks are involved:
  * stream time   seconds of tab audio received (live transcription)
  * video time    the player's video.currentTime (only the overlay knows it)
  * playlist time the HLS playlist's own timeline (lookahead)

Stored lines are in playlist time; `offset` (playlist - video) converts. It is
measured by matching the tab audio against the playlist audio (calibrate.py);
until then the overlay keeps showing live captions only.

Live line flow:
  final (stream time) ──▶ overlay maps it to video time ──▶ "line-timed" ──▶ stored
"""

from __future__ import annotations

import json
import logging
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import config
from .calibrate import find_offset, has_detail
from .lookahead import Lookahead
from .store import Store
from .transcriber import Emit, Engine, StreamSession
from .translator import ENGINES, Translator

log = logging.getLogger(__name__)

MAX_LIVE = 400  # live lines remembered for timing/translation
# Delay between a sample being played and it reaching the companion.
CAPTURE_LATENCY_S = 0.15
CALIBRATE_CHUNK_S = 12.0
CALIBRATE_SEARCH_S = 25.0
CALIBRATE_EVERY_S, RECHECK_EVERY_S = 4.0, 60.0
MAX_FAILED_MATCHES = 8
# Key D saves the last stretch here (the repo folder, outside AppData).
DEBUG_DIR = Path(__file__).resolve().parent.parent / "debug"
DUMP_BEFORE_S, DUMP_AFTER_S = 45.0, 3.0


def _write_wav(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(config.SAMPLE_RATE)
        w.writeframes(pcm.tobytes())


@dataclass
class Anchor:
    """A moment where we know both clocks; valid while playback is continuous."""

    video: float
    stream: float
    rate: float
    since_stream: float  # continuous playback since this stream time


@dataclass
class LiveLine:
    en: str
    start: float
    end: float
    words: list[dict]
    pt: str | None = None
    row_id: int | None = None
    timed: bool = False


class CaptionSession:
    def __init__(
        self,
        engine: Engine,
        translator: Translator,
        store: Store,
        emit: Emit,
        *,
        language: str = "auto",
        episode: str | None = None,
        translate_all: bool = False,
        pt_engine: str = "local",
    ) -> None:
        self.translator = translator
        # "local" translates every line on the GPU (free). With "deepl", only the lines the
        # viewer asks for are sent, unless translate_all (spends the quota).
        self.pt_engine = pt_engine if pt_engine in ENGINES else "local"
        self.translate_all = translate_all
        self.store = store
        self._emit = emit
        self._lock = threading.Lock()
        self.engine = engine
        self.episode = episode
        self._live: dict[str, LiveLine] = {}
        self._recent: list[str] = []  # last English lines, for DeepL context
        self.lookahead: Lookahead | None = None
        self._tried_streams: set[str] = set()
        # Last playhead report from the overlay.
        self._head = 0.0
        self._head_at = time.monotonic()
        self._head_playing = False
        self._head_rate = 1.0
        self._anchor: Anchor | None = None
        # playlist time - video time; None until measured.
        self.offset: float | None = store.get_offset(episode) if episode else None
        self._pending_offset: float | None = None
        self._failed_matches = 0
        self._saved_coverage: list[tuple[float, float]] = store.load_coverage(episode) if episode else []
        self._closed = threading.Event()
        self.stream = StreamSession(engine, self._on_stream_event, language=language, gate=self._live_needed)
        threading.Thread(target=self._calibration_loop, name="calibrate", daemon=True).start()

    def close(self) -> None:
        self._closed.set()
        self.stream.close()
        self._stop_lookahead()

    # ---- clocks ----------------------------------------------------------------
    def set_playhead(self, t: float, playing: bool, rate: float) -> None:
        rate = rate or 1.0
        self._head, self._head_at, self._head_playing, self._head_rate = t, time.monotonic(), playing, rate
        s = self.stream.stream_time()
        anchor = self._anchor
        if not playing:
            self._anchor = None
            return
        if anchor is not None and abs(anchor.rate - rate) < 1e-3:
            predicted = anchor.video + (s - anchor.stream) * rate
            if abs(predicted - t) < 0.4:
                # Still continuous: refresh the reference, keep the start.
                self._anchor = Anchor(t, s, rate, anchor.since_stream)
                return
        self._anchor = Anchor(t, s, rate, s)

    def _video_at_stream(self, s: float) -> float | None:
        anchor = self._anchor
        if anchor is None or s < anchor.since_stream:
            return None
        return anchor.video + (s - anchor.stream - CAPTURE_LATENCY_S) * anchor.rate

    def playhead(self) -> float:
        """Video time now (extrapolated from the last report)."""
        if not self._head_playing:
            return self._head
        return self._head + (time.monotonic() - self._head_at) * self._head_rate

    def playlist_playhead(self) -> float:
        return self.playhead() + (self.offset or 0.0)

    def _live_needed(self) -> bool:
        if self.offset is None:
            return True
        t = self.playlist_playhead()
        start, end = max(0.0, t - 8.0), t + 1.0
        look = self.lookahead
        if look is None:
            # Before the stream is found again (page reload): the saved transcript.
            return not any(s <= start + 0.05 and end <= e + 0.05 for s, e in self._saved_coverage)
        return look.failed or not look.covers(start, end)

    # ---- calibration -------------------------------------------------------------
    def _calibration_loop(self) -> None:
        while not self._closed.wait(CALIBRATE_EVERY_S if self.offset is None else RECHECK_EVERY_S):
            try:
                self._calibrate_once()
            except Exception:  # noqa: BLE001
                log.exception("calibration failed")

    def _calibrate_once(self) -> None:
        look = self.lookahead
        if look is None or look.failed or look.playlist is None or not self.episode:
            return
        s_end = self.stream.stream_time()
        s_start = s_end - CALIBRATE_CHUNK_S
        v_start = self._video_at_stream(s_start)
        anchor = self._anchor
        if v_start is None or anchor is None or s_start < anchor.since_stream + 0.5:
            return  # need 12 s of uninterrupted playback
        live = self.stream.history(s_start, s_end)
        if live is None or not has_detail(live):
            return
        guess = self.offset or 0.0
        ref = look.audio_between(v_start + guess - CALIBRATE_SEARCH_S, v_start + guess + CALIBRATE_CHUNK_S + CALIBRATE_SEARCH_S)
        if ref is None:
            return
        match = find_offset(live, v_start, ref[0], ref[1])
        if match is None:
            return
        log.info("calibration: offset %.2f s (score %.2f, margin %.2f)", match.offset, match.score, match.margin)

        if not match.usable:
            self._failed_matches += 1
            if self.offset is None and self._failed_matches >= MAX_FAILED_MATCHES:
                log.warning("calibration: stream audio doesn't match the tab, giving up on lookahead")
                look.fail("o áudio do stream não bate com o da aba")
                self._emit(look.status())
            return
        self._failed_matches = 0

        if self.offset is not None and abs(match.offset - self.offset) < 0.25:
            self._pending_offset = None
            return  # still right
        # A strong match is enough; otherwise wait for two that agree.
        confirmed = match.strong or (
            self._pending_offset is not None and abs(match.offset - self._pending_offset) < 0.15
        )
        if not confirmed:
            self._pending_offset = match.offset
            return
        self._pending_offset = None
        self.offset = round(match.offset, 3)
        self.store.set_offset(self.episode, self.offset)
        log.info("calibration: clocks locked, playlist = video %+.2f s", self.offset)
        self._emit({"type": "offset", "episode": self.episode, "offset": self.offset})

    def start_lookahead(self, url: str, headers: dict[str, str], text: str | None = None) -> None:
        if not self.episode or url in self._tried_streams:
            return
        if self.lookahead is not None and not self.lookahead.failed:
            return  # already reading a stream for this episode
        self._tried_streams.add(url)
        self._stop_lookahead()
        log.info("lookahead stream: %s", url[:120])
        self.lookahead = Lookahead(
            self.engine,
            self.store,
            self.episode,
            url,
            headers,
            text=text,
            on_lines=self._on_lookahead_lines,
            on_status=self._emit,
            playhead=self.playlist_playhead,
            language_hint=lambda: self.stream.language,
        )
        if self.lookahead.was_reset:
            self.send_transcript()  # the overlay drops the outdated lines

    def _stop_lookahead(self) -> None:
        if self.lookahead is not None:
            self.lookahead.stop()
            self.lookahead = None

    def lookahead_status(self) -> dict:
        if self.lookahead is None:
            return {"type": "lookahead", "state": "idle", "message": None, "duration": 0, "done": 0, "covered": []}
        return self.lookahead.status()

    def _on_lookahead_lines(self, lines: list[dict]) -> None:
        self._emit({"type": "lines", "episode": self.episode, "lines": lines})
        if self._auto():
            threading.Thread(target=self._fill_translations, args=(lines,), daemon=True).start()

    # ---- live lines ------------------------------------------------------
    def _on_stream_event(self, msg: dict) -> None:
        if msg.get("type") != "final":
            self._emit(msg)
            return
        line_id = msg["id"]
        line = LiveLine(en=msg["text"], start=msg["start"], end=msg["end"], words=msg["words"])
        with self._lock:
            self._live[line_id] = line
            if len(self._live) > MAX_LIVE:
                self._live.pop(next(iter(self._live)))
            context = " ".join(self._recent[-2:])
            self._recent = (self._recent + [line.en])[-3:]
        self._emit(msg)
        if self._auto():
            self.translator.translate(
                line.en, context, lambda pt, i=line_id: self._on_translated(i, pt), self.pt_engine
            )

    def _on_translated(self, line_id: str, pt: str) -> None:
        with self._lock:
            line = self._live.get(line_id)
            if line is None:
                return
            line.pt = pt
            row_id = line.row_id
        if row_id is not None:
            self.store.set_pt(row_id, pt)
        self._emit({"type": "translation", "id": line_id, "pt": pt})

    def line_timed(self, line_id: str, vs: float, ve: float) -> None:
        """The overlay placed a live line on the video timeline: cache it (in playlist time)."""
        if self.offset is None:
            if self.lookahead is not None and not self.lookahead.failed:
                return  # clocks not matched yet; the lookahead will cover it anyway
            # No stream at all for this episode: playlist time = video time.
            self.offset = 0.0
            if self.episode:
                self.store.set_offset(self.episode, 0.0)
        vs, ve = vs + self.offset, ve + self.offset
        with self._lock:
            line = self._live.get(line_id)
            if line is None or line.timed or not self.episode:
                return
            line.timed = True
            shift = vs - line.start
            words = [{"w": w["w"], "s": round(w["s"] + shift, 2), "e": round(w["e"] + shift, 2)} for w in line.words]
            episode, en, pt = self.episode, line.en, line.pt
        row_id = self.store.insert_line(episode, round(vs, 2), round(ve, 2), en, pt, words)
        with self._lock:
            line.row_id = row_id
            if line.pt and line.pt != pt:  # translation landed while inserting
                self.store.set_pt(row_id, line.pt)

    # ---- debugging --------------------------------------------------------
    def dump(self, note: str = "") -> str:
        """Saves the last ~45 s (playlist + tab audio, captions, log) for analysis."""
        folder = DEBUG_DIR / time.strftime("%Y%m%d-%H%M%S")
        folder.mkdir(parents=True, exist_ok=True)
        video = self.playhead()
        playlist_t = self.playlist_playhead()
        info: dict = {
            "note": note[:300],
            "episode": self.episode,
            "video_playhead": round(video, 2),
            "offset": self.offset,
            "playlist_playhead": round(playlist_t, 2),
        }
        look = self.lookahead
        if look is not None:
            info["lookahead"] = look.status()
            got = look.audio_between(playlist_t - DUMP_BEFORE_S, playlist_t + DUMP_AFTER_S)
            if got is not None:
                _write_wav(folder / "playlist.wav", got[0])
                info["playlist_wav_start"] = round(got[1], 3)
        s_end = self.stream.stream_time()
        for span in (40.0, 30.0, 20.0):
            tab = self.stream.history(s_end - span, s_end)
            if tab is not None:
                _write_wav(folder / "tab.wav", tab)
                start_video = self._video_at_stream(s_end - span)
                info["tab_wav_video_start"] = None if start_video is None else round(start_video, 3)
                break
        if self.episode:
            lo, hi = playlist_t - DUMP_BEFORE_S - 5, playlist_t + DUMP_AFTER_S + 5
            info["lines"] = [l for l in self.store.load_lines(self.episode) if l["ve"] >= lo and l["vs"] <= hi]
        (folder / "info.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            log_lines = (config.log_dir() / "companion.log").read_text(encoding="utf-8", errors="replace").splitlines()
            (folder / "companion.log").write_text("\n".join(log_lines[-600:]) + "\n", encoding="utf-8")
        except OSError:
            pass
        log.info("debug dump: %s (video %.1f s, playlist %.1f s)", folder, video, playlist_t)
        return folder.name

    # ---- cached transcript -----------------------------------------------
    def set_episode(self, episode: str | None) -> None:
        with self._lock:
            changed = episode != self.episode
            self.episode = episode
            if changed:
                self._live.clear()
                self._recent.clear()
                self._tried_streams.clear()
        if changed:
            self._stop_lookahead()
            self.offset = self.store.get_offset(episode) if episode else None
            self._saved_coverage = self.store.load_coverage(episode) if episode else []
            self._pending_offset = None
            self._failed_matches = 0
            self._emit(self.lookahead_status())
        log.info("episode: %s", episode)
        self.send_transcript()

    def send_transcript(self) -> None:
        episode = self.episode
        lines = self.store.load_lines(episode) if episode else []
        engine = self.pt_engine
        for line in lines:  # Portuguese from the engine in use (the other one's may be saved too)
            line["pt"] = self.translator.cached(line["en"], engine)
        if self.offset is None and episode and lines and not self.store.load_coverage(episode):
            # Only live captions were ever saved here: they are in video time.
            self.offset = 0.0
        self._emit({"type": "transcript", "episode": episode, "offset": self.offset, "lines": lines})
        missing = [line for line in lines if not line["pt"]]
        if missing and self._auto():
            threading.Thread(target=self._fill_translations, args=(missing,), daemon=True).start()

    def _auto(self) -> bool:
        """Translate every line as it arrives (otherwise only on request)."""
        return self.pt_engine == "local" or self.translate_all

    def set_translate_mode(self, translate_all: bool, engine: str) -> None:
        engine = engine if engine in ENGINES else "local"
        was_auto, changed = self._auto(), engine != self.pt_engine
        self.translate_all, self.pt_engine = translate_all, engine
        if changed:
            self.send_transcript()  # same lines, Portuguese from the other engine
        elif self._auto() and not was_auto and self.episode:
            self.send_transcript()  # fills what is missing

    def translate_line(self, line_id: str, en: str, context: str) -> None:
        """One line the viewer wants in Portuguese (hover, T, a clicked word)."""
        pt = self.translator.translate_now(en, context, self.pt_engine)
        if not pt:
            return
        if line_id.startswith("l"):
            self._on_translated(line_id, pt)
            return
        if line_id.startswith("c") and line_id[1:].isdigit():
            self.store.set_pt(int(line_id[1:]), pt)
        self._emit({"type": "translation", "id": line_id, "pt": pt})

    def _fill_translations(self, lines: list[dict]) -> None:
        engine = self.pt_engine
        if engine == "local":
            for line, pt in zip(lines, self.translator.translate_many([l["en"] for l in lines], engine)):
                if pt and engine == self.pt_engine:
                    self.store.set_pt(int(line["id"][1:]), pt)
                    self._emit({"type": "translation", "id": line["id"], "pt": pt})
            return
        previous: list[str] = []
        for line in lines:
            if engine != self.pt_engine:
                return  # the viewer switched engines
            pt = self.translator.translate_now(line["en"], " ".join(previous[-2:]), engine)
            previous.append(line["en"])
            if not pt:
                if self.translator.state != "ok":
                    return  # no key / quota: stop trying
                continue
            self.store.set_pt(int(line["id"][1:]), pt)
            self._emit({"type": "translation", "id": line["id"], "pt": pt})
