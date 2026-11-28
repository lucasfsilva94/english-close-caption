"""One captioned tab: live transcription + translation + per-episode cache.

Video time is only known by the overlay (it sits next to the <video>), so the
flow for a live line is:

  final (stream time) ──▶ overlay maps it to video time ──▶ "line-timed" ──▶ stored

Cached lines (already in video time) are sent as a "transcript" so the overlay
can show them in sync, without waiting for Whisper.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .lookahead import Lookahead
from .store import Store
from .transcriber import Emit, Engine, StreamSession
from .translator import Translator

log = logging.getLogger(__name__)

MAX_LIVE = 400  # live lines remembered for timing/translation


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
    ) -> None:
        self.translator = translator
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
        self.stream = StreamSession(engine, self._on_stream_event, language=language, gate=self._live_needed)

    def close(self) -> None:
        self.stream.close()
        self._stop_lookahead()

    # ---- playhead + lookahead ------------------------------------------------
    def set_playhead(self, t: float, playing: bool, rate: float) -> None:
        self._head, self._head_at, self._head_playing, self._head_rate = t, time.monotonic(), playing, rate or 1.0

    def playhead(self) -> float:
        if not self._head_playing:
            return self._head
        return self._head + (time.monotonic() - self._head_at) * self._head_rate

    def _live_needed(self) -> bool:
        look = self.lookahead
        if look is None or look.failed:
            return True
        t = self.playhead()
        return not look.covers(max(0.0, t - 8.0), t + 1.0)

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
            playhead=self.playhead,
        )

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
        self.translator.translate(line.en, context, lambda pt, i=line_id: self._on_translated(i, pt))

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
        """The overlay placed a live line on the video timeline: cache it."""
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
            self._emit(self.lookahead_status())
        log.info("episode: %s", episode)
        self.send_transcript()

    def send_transcript(self) -> None:
        episode = self.episode
        lines = self.store.load_lines(episode) if episode else []
        self._emit({"type": "transcript", "episode": episode, "lines": lines})
        missing = [line for line in lines if not line["pt"]]
        if missing:
            threading.Thread(target=self._fill_translations, args=(missing,), daemon=True).start()

    def _fill_translations(self, lines: list[dict]) -> None:
        previous: list[str] = []
        for line in lines:
            pt = self.translator.translate_now(line["en"], " ".join(previous[-2:]))
            previous.append(line["en"])
            if not pt:
                if self.translator.state != "ok":
                    return  # no key / quota: stop trying
                continue
            self.store.set_pt(int(line["id"][1:]), pt)
            self._emit({"type": "translation", "id": line["id"], "pt": pt})
