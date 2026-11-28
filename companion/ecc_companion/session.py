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
from dataclasses import dataclass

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
        self.episode = episode
        self._live: dict[str, LiveLine] = {}
        self._recent: list[str] = []  # last English lines, for DeepL context
        self.stream = StreamSession(engine, self._on_stream_event, language=language)

    def close(self) -> None:
        self.stream.close()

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
