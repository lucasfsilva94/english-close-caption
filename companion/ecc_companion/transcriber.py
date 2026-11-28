"""Whisper engine and the live streaming session.

A session receives 16 kHz mono PCM from the extension, cuts it into utterances
with Silero VAD and transcribes each one with faster-whisper:

* while someone is talking, the growing utterance is re-transcribed about every
  0.6 s with a cheap decode and sent as a "partial" caption;
* when the speaker pauses (or the utterance gets too long) it is transcribed
  with beam search and word timestamps and sent as a "final" caption.

Times in messages are seconds since the session started (stream time).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Callable

import numpy as np

from . import config

log = logging.getLogger(__name__)

SR = config.SAMPLE_RATE

# How long a pause closes an utterance.
END_SILENCE_S = 0.6
# Force a cut when someone talks without pausing for this long.
MAX_UTTERANCE_S = 10.0
# Minimum new audio before doing another step.
STEP_S = 0.4
PARTIAL_INTERVAL_S = 0.6
# Never hold more than this much audio (e.g. while the model is loading).
MAX_BUFFER_S = 30.0
PAD_BEFORE_S = 0.25
PAD_AFTER_S = 0.2
FALLBACK_TEMPERATURES = (0.0, 0.2, 0.4, 0.6, 0.8)
# Recent raw audio kept for clock calibration.
HISTORY_S = 40.0
# Language vote: how many utterances (each at least MIN_VOTE_S long).
LANG_VOTES = 3
MIN_VOTE_S = 1.5

# Things Whisper likes to "hear" in music or silence.
HALLUCINATIONS = {
    "thank you",
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "subscribe to my channel",
    "you",
    "bye",
    "music",
    "applause",
}
_NORMALISE = re.compile(r"[^a-z ]+")

Emit = Callable[[dict], None]


def _normalise(text: str) -> str:
    return " ".join(_NORMALISE.sub(" ", text.lower()).split())


def normalise(text: str) -> str:
    return _normalise(text)


def _is_hallucination(text: str) -> bool:
    norm = _normalise(text)
    if not norm:
        return True
    if norm in HALLUCINATIONS:
        return True
    if norm.startswith(("subtitles by", "subtitled by", "captions by", "transcribed by", "transcription by")):
        return True
    return False


class Engine:
    """Loads the Whisper model once and serialises GPU access."""

    def __init__(self) -> None:
        self.state = "loading"
        self.model_name = config.MODEL_NAME
        self.device = "cuda"
        self.error: str | None = None
        self.ready = threading.Event()
        self._model = None
        self._gpu_lock = threading.Lock()
        self._listeners: list[Callable[[str], None]] = []

    # -- state ---------------------------------------------------------
    def on_state(self, listener: Callable[[str], None]) -> None:
        self._listeners.append(listener)

    def _set_state(self, state: str) -> None:
        self.state = state
        for listener in list(self._listeners):
            try:
                listener(state)
            except Exception:  # noqa: BLE001 - a broken listener must not kill loading
                log.exception("state listener failed")

    # -- loading -------------------------------------------------------
    def load(self) -> None:
        from faster_whisper import WhisperModel

        try:
            log.info("loading %s on cuda (float16)", self.model_name)
            self._model = WhisperModel(self.model_name, device="cuda", compute_type="float16")
            self._warm_up()
        except Exception as exc:  # noqa: BLE001
            log.exception("GPU load failed, falling back to CPU")
            self.error = f"GPU: {exc}"
            self.model_name = config.CPU_FALLBACK_MODEL
            self.device = "cpu"
            self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
            self._warm_up()
        log.info("model ready: %s on %s", self.model_name, self.device)
        self.ready.set()
        self._set_state("ready")

    def _warm_up(self) -> None:
        silence = np.zeros(SR, dtype=np.float32)
        segments, _ = self._model.transcribe(silence, language="en", beam_size=1)
        list(segments)

    # -- transcription -------------------------------------------------
    def transcribe(
        self,
        audio: np.ndarray,
        *,
        language: str | None,
        final: bool,
        prompt: str | None = None,
    ):
        """Returns (segments, info). Segments are fully materialised."""
        with self._gpu_lock:
            segments, info = self._model.transcribe(
                audio,
                language=language,
                task="transcribe",
                beam_size=5 if final else 1,
                best_of=1,
                temperature=0.0,
                condition_on_previous_text=False,
                initial_prompt=prompt,
                word_timestamps=final,
                vad_filter=False,
                without_timestamps=not final,
            )
            return list(segments), info

    def language_probs(self, audio: np.ndarray, *, vad: bool = True) -> dict[str, float]:
        """Spoken-language probabilities of a stretch (its speech only, with `vad`)."""
        with self._gpu_lock:
            _, _, probs = self._model.detect_language(
                audio, vad_filter=vad, language_detection_segments=2 if vad else 1
            )
        return dict(probs)

    def transcribe_window(self, audio: np.ndarray, *, language: str | None):
        """Long audio (lookahead): built-in VAD, word timestamps.

        No initial prompt: with one, Whisper tends to repeat the previous lines
        over hard-to-hear speech. Temperature fallback re-decodes a segment
        that comes out repetitive ("a beast of a beast of…").
        """
        from faster_whisper.vad import VadOptions

        with self._gpu_lock:
            segments, info = self._model.transcribe(
                audio,
                language=language,
                task="transcribe",
                beam_size=5,
                temperature=FALLBACK_TEMPERATURES,
                compression_ratio_threshold=2.2,
                condition_on_previous_text=False,
                word_timestamps=True,
                vad_filter=True,
                vad_parameters=VadOptions(threshold=0.4, min_silence_duration_ms=500, speech_pad_ms=250),
            )
            return list(segments), info

    def transcribe_clip(self, audio: np.ndarray, *, language: str | None):
        """A short stretch with speech that the window pass left uncaptioned."""
        with self._gpu_lock:
            segments, info = self._model.transcribe(
                audio,
                language=language,
                task="transcribe",
                beam_size=5,
                temperature=FALLBACK_TEMPERATURES,
                compression_ratio_threshold=2.2,
                condition_on_previous_text=False,
                word_timestamps=True,
                vad_filter=False,
            )
            return list(segments), info


def is_hallucination(text: str) -> bool:
    return _is_hallucination(text)


class StreamSession:
    def __init__(
        self,
        engine: Engine,
        emit: Emit,
        language: str = "auto",
        gate: Callable[[], bool] | None = None,
    ) -> None:
        from faster_whisper.vad import VadOptions

        self.engine = engine
        self.emit = emit
        # Returns False while live transcription isn't needed (lookahead covers it).
        self.gate = gate
        self.vad_options = VadOptions(
            threshold=0.5,
            min_speech_duration_ms=200,
            min_silence_duration_ms=300,
            speech_pad_ms=0,
        )
        # Forced language ("en", "ja"...) or None while auto-detecting.
        self.language: str | None = None if language == "auto" else language
        self._votes: list[str] = []

        self._lock = threading.Lock()
        self._buf = np.zeros(0, dtype=np.float32)
        self._buf_t0 = 0.0  # stream time of _buf[0]
        self._new = 0
        self._total = 0  # samples received since the session started
        self._hist = np.zeros(0, dtype=np.float32)
        self._wake = threading.Event()
        self._closed = False

        self._next_id = 1
        self._last_partial = 0.0
        self._partial_shown = False
        self._context = ""  # recent final text, used as prompt

        self._thread = threading.Thread(target=self._run, name="stream-session", daemon=True)
        self._thread.start()

    # -- input ---------------------------------------------------------
    def feed(self, pcm: bytes) -> None:
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        with self._lock:
            self._buf = np.concatenate([self._buf, audio])
            self._new += len(audio)
            self._total += len(audio)
            # Raw recent audio, kept for clock calibration (see calibrate.py).
            self._hist = np.concatenate([self._hist, audio])[-int(HISTORY_S * SR) :]
            overflow = len(self._buf) - int(MAX_BUFFER_S * SR)
            if overflow > 0:
                self._buf = self._buf[overflow:]
                self._buf_t0 += overflow / SR
        if self._new >= STEP_S * SR:
            self._wake.set()

    def close(self) -> None:
        self._closed = True
        self._wake.set()

    def _now(self) -> float:
        """Stream time of the newest audio received (lets the overlay map to video time)."""
        return round(self._total / SR, 2)

    def stream_time(self) -> float:
        return self._total / SR

    def history(self, start: float, end: float) -> np.ndarray | None:
        """Raw audio between two stream times, if still in memory."""
        with self._lock:
            hist_end = self._total / SR
            hist_start = hist_end - len(self._hist) / SR
            if start < hist_start or end > hist_end or end <= start:
                return None
            a = int(round((start - hist_start) * SR))
            b = int(round((end - hist_start) * SR))
            return self._hist[a:b].copy()

    # -- worker --------------------------------------------------------
    def _run(self) -> None:
        self.engine.ready.wait()
        while not self._closed:
            self._wake.wait(0.5)
            self._wake.clear()
            with self._lock:
                if self._new < STEP_S * SR:
                    continue
                buf = self._buf.copy()
                t0 = self._buf_t0
                self._new = 0
            try:
                self._step(buf, t0)
            except Exception:  # noqa: BLE001
                log.exception("transcription step failed")

    def _trim(self, n_samples: int) -> None:
        if n_samples <= 0:
            return
        with self._lock:
            self._buf = self._buf[n_samples:]
            self._buf_t0 += n_samples / SR

    def _step(self, buf: np.ndarray, t0: float) -> None:
        from faster_whisper.vad import get_speech_timestamps

        speech = get_speech_timestamps(buf, self.vad_options)
        if not speech:
            self._clear_partial()
            self._trim(len(buf) - int(0.5 * SR))
            return

        start = max(0, speech[0]["start"] - int(PAD_BEFORE_S * SR))
        last_end = speech[-1]["end"]
        silence_after = (len(buf) - last_end) / SR

        if self.language not in (None, "en") or (self.gate is not None and not self.gate()):
            # Non-English audio (translation mode comes later) or the lookahead
            # already has this part: keep consuming audio without the GPU.
            self._clear_partial()
            self._trim(last_end if silence_after >= END_SILENCE_S else start)
            return

        if silence_after >= END_SILENCE_S:
            end = min(len(buf), last_end + int(PAD_AFTER_S * SR))
            self._finalise(buf[start:end], t0 + start / SR, keep_last=False)
            self._trim(end)
        elif (len(buf) - start) / SR >= MAX_UTTERANCE_S:
            cut = self._finalise(buf[start:], t0 + start / SR, keep_last=True)
            self._trim(start + cut)
        elif time.monotonic() - self._last_partial >= PARTIAL_INTERVAL_S:
            self._partial(buf[start:], t0 + start / SR)

    def _partial(self, audio: np.ndarray, start_t: float) -> None:
        self._last_partial = time.monotonic()
        segments, _ = self.engine.transcribe(
            audio, language=self.language or None, final=False, prompt=self._context or None
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        if not text or _is_hallucination(text):
            return
        self._partial_shown = True
        self.emit({"type": "partial", "id": f"l{self._next_id}", "start": round(start_t, 2), "now": self._now(), "text": text})

    def _clear_partial(self) -> None:
        if self._partial_shown:
            self._partial_shown = False
            self.emit({"type": "partial", "id": f"l{self._next_id}", "text": ""})

    def _finalise(self, audio: np.ndarray, start_t: float, *, keep_last: bool) -> int:
        """Transcribe and emit finals. Returns how many samples were consumed."""
        segments, info = self.engine.transcribe(
            audio, language=self.language, final=True, prompt=self._context or None
        )
        consumed = len(audio)
        if keep_last and len(segments) > 1:
            # The last segment is probably cut mid-sentence: keep it for the next round.
            last = segments.pop()
            consumed = int(last.start * SR)

        if self.language is None:
            self._vote(info.language, len(audio) / SR)
            if self.language not in (None, "en"):
                self._clear_partial()
                return consumed

        for seg in segments:
            text = seg.text.strip()
            if _is_hallucination(text):
                continue
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                continue
            words = [
                {"w": w.word.strip(), "s": round(start_t + w.start, 2), "e": round(start_t + w.end, 2)}
                for w in (seg.words or [])
                if w.word.strip()
            ]
            self.emit(
                {
                    "type": "final",
                    "id": f"l{self._next_id}",
                    "start": round(start_t + seg.start, 2),
                    "end": round(start_t + seg.end, 2),
                    "text": text,
                    "words": words,
                    "now": self._now(),
                }
            )
            self._next_id += 1
            self._context = (self._context + " " + text)[-200:]
        self._partial_shown = False
        return consumed

    def _vote(self, language: str, duration_s: float) -> None:
        if duration_s < MIN_VOTE_S:
            return
        self._votes.append(language)
        if len(self._votes) < LANG_VOTES:
            return
        winner = max(set(self._votes), key=self._votes.count)
        self.language = winner
        log.info("language decided: %s (votes %s)", winner, self._votes)
        self.emit({"type": "language", "lang": winner})
