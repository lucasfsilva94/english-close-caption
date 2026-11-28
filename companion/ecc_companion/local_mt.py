"""English -> Portuguese on this PC: OPUS-MT (Helsinki-NLP opus-mt-tc-big-en-pt, CC-BY 4.0)
converted for CTranslate2, the same runtime faster-whisper uses. Free and unlimited; the
model (~240 MB) is downloaded from Hugging Face the first time it is needed."""

from __future__ import annotations

import logging
import re
import threading
from typing import Callable

log = logging.getLogger(__name__)

# CTranslate2 int8 conversions of the official model, pinned to a commit so the files never change.
MODEL_SOURCES = [
    ("gabrielsmash/opus-mt-tc-big-en-pt-ct2-int8", "a5c120fb8f4be9de1305ada4196e99a914aa6b5e"),
    ("ooeoeo/opus-mt-tc-big-en-pt-ct2-float16", "1b42ae200c9d9149b316a043b0b56874abcd62f8"),
]
# Target-language token the model expects: Brazilian or European Portuguese.
LANG_TOKENS = {"PT-BR": ">>pob<<", "PT": ">>por<<", "PT-PT": ">>por<<"}
BATCH = 32
# Capitals missing from the model's vocabulary ("Ótimo!" comes out as "<unk>timo!").
MISSING_CAPS = "ÓÊÇÔÚÍÂÕÀ"
# A word gloss starting with one of these takes the next word too ("Eu vou", "se esquivar").
LEADING = {"eu", "você", "se", "o", "a", "os", "as", "um", "uma", "ele", "ela", "nós", "eles"}


class LocalMT:
    def __init__(self) -> None:
        self.state = "idle"  # idle | loading | ok | error
        self.message: str | None = None
        self._model = None
        self._src = None
        self._tgt = None
        self._vocab: set[str] = set()
        self._lock = threading.Lock()
        self._listeners: list[Callable[[], None]] = []

    def on_change(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def _set(self, state: str, message: str | None) -> None:
        self.state, self.message = state, message
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                log.exception("local MT listener failed")

    @staticmethod
    def supports(target: str) -> bool:
        return target.upper() in LANG_TOKENS

    def _load(self) -> bool:
        """Loads the model once (downloading it if needed). Call with the lock held."""
        if self._model is not None:
            return True
        self._set("loading", "Baixando o tradutor local (~240 MB, só na primeira vez)…")
        try:
            import ctranslate2
            import sentencepiece
            from huggingface_hub import snapshot_download

            folder = None
            for repo, revision in MODEL_SOURCES:
                try:
                    folder = snapshot_download(repo, revision=revision)
                    break
                except Exception as exc:  # noqa: BLE001
                    log.warning("local MT: %s unavailable: %s", repo, exc)
            if folder is None:
                raise RuntimeError("não consegui baixar o modelo (sem internet?)")
            if ctranslate2.get_cuda_device_count() > 0:
                try:
                    model = ctranslate2.Translator(folder, device="cuda", compute_type="int8_float16")
                except Exception as exc:  # noqa: BLE001
                    log.warning("local MT: GPU unavailable (%s), using the CPU", exc)
                    model = ctranslate2.Translator(folder, device="cpu", compute_type="int8")
            else:
                model = ctranslate2.Translator(folder, device="cpu", compute_type="int8")
            self._src = sentencepiece.SentencePieceProcessor(model_file=f"{folder}/source.spm")
            self._tgt = sentencepiece.SentencePieceProcessor(model_file=f"{folder}/target.spm")
            self._vocab = {self._tgt.id_to_piece(i) for i in range(self._tgt.get_piece_size())}
            self._model = model
        except Exception as exc:  # noqa: BLE001
            log.exception("local MT failed to load")
            self._set("error", f"Tradutor local indisponível: {exc}")
            return False
        log.info("local MT ready (%s)", self._model.device)
        self._set("ok", None)
        return True

    def preload(self, target: str) -> None:
        """Downloads/loads the model in the background, so the first line isn't kept waiting."""
        if not self.supports(target):
            return

        def job() -> None:
            with self._lock:
                self._load()

        threading.Thread(target=job, name="local-mt-load", daemon=True).start()

    def translate(self, texts: list[str], target: str) -> list[str | None]:
        token = LANG_TOKENS.get(target.upper())
        if not texts or token is None:
            return [None] * len(texts)
        with self._lock:
            if not self._load():
                return [None] * len(texts)
            out: list[str | None] = []
            for i in range(0, len(texts), BATCH):
                chunk = texts[i : i + BATCH]
                tokens = [[token] + self._src.encode(t, out_type=str) for t in chunk]
                try:
                    results = self._model.translate_batch(
                        tokens,
                        beam_size=4,
                        # Short lines ("Look,") tend to repeat themselves: cap the length, block loops.
                        max_decoding_length=min(256, int(1.6 * max(map(len, tokens))) + 4),
                        no_repeat_ngram_size=4,
                        repetition_penalty=1.2,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("local MT failed")
                    out.extend([None] * len(chunk))
                    continue
                out.extend(_collapse(self._decode(r.hypotheses[0]), t) or None for t, r in zip(chunk, results))
            return out

    def _decode(self, pieces: list[str]) -> str:
        """Decodes, guessing the capital letter behind an <unk> from the rest of the word."""
        fixed: list[str] = []
        for i, piece in enumerate(pieces):
            if piece != "<unk>":
                fixed.append(piece)
                continue
            rest = ""
            for nxt in pieces[i + 1 :]:
                if nxt.startswith("▁") or not nxt.isalpha():
                    break
                rest += nxt
            guess = next((c for c in MISSING_CAPS if "▁" + c.lower() + rest in self._vocab), None)
            if guess is None and rest:
                guess = next((c for c in MISSING_CAPS if c.lower() + rest in self._vocab), "")
            fixed.append(guess or "")
        return "".join(fixed).replace("▁", " ").strip()

    def translate_word(self, word: str, target: str) -> str | None:
        """A dictionary-style gloss of one word. MT models repeat themselves on lone words,
        so tokens may not repeat and only the first word of the answer is kept."""
        token = LANG_TOKENS.get(target.upper())
        if not word or token is None:
            return None
        with self._lock:
            if not self._load():
                return None
            tokens = [token] + self._src.encode(word, out_type=str)
            try:
                result = self._model.translate_batch(
                    [tokens], beam_size=5, num_hypotheses=5, max_decoding_length=len(tokens) + 2, no_repeat_ngram_size=1
                )[0]
            except Exception:  # noqa: BLE001
                log.exception("local MT failed")
                return None
        for hypothesis in result.hypotheses:
            words = [w.strip(".,;:!?\"'()") for w in self._decode(hypothesis).split()]
            words = [w for w in words if w]
            if not words:
                continue
            gloss = " ".join(words[:2]) if words[0].lower() in LEADING and len(words) > 1 else words[0]
            return gloss if word[:1].isupper() else gloss[:1].lower() + gloss[1:]
        return None


def _run(words: list[str]) -> int:
    """Longest run of the same word in a row."""
    best = run = 1 if words else 0
    for a, b in zip(words, words[1:]):
        run = run + 1 if a == b else 1
        best = max(best, run)
    return best


def _collapse(text: str, source: str) -> str:
    """Cuts a word repeated in a row more often than in the English ("Look," -> "Olha, olha, olha.")."""
    key = lambda w: re.sub(r"\W", "", w).lower()  # noqa: E731
    allowed = max(1, _run([key(w) for w in source.split()]))
    words = text.split()
    out: list[str] = []
    run = 0
    for i, w in enumerate(words):
        run = run + 1 if i and key(w) == key(words[i - 1]) and key(w) else 1
        if run <= allowed:
            out.append(w)
        elif out and re.search(r"[.!?…]$", w) and not re.search(r"[.!?…]$", out[-1]):
            out[-1] = out[-1].rstrip(",;:") + w[-1]  # keep the sentence's final punctuation
    return " ".join(out)
