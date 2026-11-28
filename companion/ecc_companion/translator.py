"""English -> Portuguese via the DeepL API or the local model (local_mt), with a cache."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

from . import config
from .local_mt import LocalMT
from .store import Store

log = logging.getLogger(__name__)

TIMEOUT_S = 10
# "local": OPUS-MT on this PC (free, unlimited); "deepl": better, spends the DeepL quota.
ENGINES = ("local", "deepl")


class DeepLError(Exception):
    pass


class Translator:
    """Translates one caption line at a time on a background thread."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deepl")
        self.state = "unknown"  # ok | missing-key | error
        self.message: str | None = None
        self._listeners: list[Callable[[dict], None]] = []
        self._lock = threading.Lock()
        self.local = LocalMT()
        self.local.on_change(self._notify)
        self._refresh_key_state()

    # ---- status ----------------------------------------------------------
    def info(self) -> dict:
        self._refresh_key_state()
        return self._info()

    def _info(self) -> dict:
        return {
            "state": self.state,
            "message": self.message,
            "target": self._target(),
            "local": {"state": self.local.state, "message": self.local.message},
        }

    def on_change(self, listener: Callable[[dict], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _set(self, state: str, message: str | None) -> None:
        if (state, message) == (self.state, self.message):
            return
        self.state, self.message = state, message
        self._notify()

    def _notify(self) -> None:
        info = self._info()
        for listener in list(self._listeners):
            try:
                listener(info)
            except Exception:  # noqa: BLE001
                log.exception("translator listener failed")

    def _key(self) -> str:
        return str(config.user_config().get("deepl_api_key") or "").strip()

    def target(self) -> str:
        return self._target()

    def _target(self) -> str:
        return str(config.user_config().get("target_lang") or "PT-BR")

    def _refresh_key_state(self) -> None:
        if not self._key():
            self._set("missing-key", "Coloque a chave do DeepL no config.json")
        elif self.state == "missing-key" or self.state == "unknown":
            self._set("ok", None)

    # ---- API -------------------------------------------------------------
    def _endpoint(self, path: str) -> str:
        host = "api-free.deepl.com" if self._key().endswith(":fx") else "api.deepl.com"
        return f"https://{host}{path}"

    def _request(self, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self._endpoint(path),
            data=data,
            method="POST" if body is not None else "GET",
            headers={
                "Authorization": f"DeepL-Auth-Key {self._key()}",
                "Content-Type": "application/json",
                "User-Agent": "english-cc/0.2",
            },
        )
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 - fixed DeepL host
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 403:
                    raise DeepLError("Chave do DeepL inválida") from exc
                if exc.code == 456:
                    raise DeepLError("Cota mensal do DeepL esgotada") from exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.0 + attempt)
                    continue
                raise DeepLError(f"DeepL respondeu HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < 2:
                    time.sleep(1.0)
                    continue
                raise DeepLError("Sem conexão com o DeepL") from exc
        raise DeepLError("DeepL indisponível")

    def usage(self) -> dict | None:
        if not self._key():
            return None
        try:
            data = self._request("/v2/usage")
        except DeepLError as exc:
            self._set("error", str(exc))
            return None
        return {"count": data.get("character_count", 0), "limit": data.get("character_limit", 0)}

    def cache_target(self, engine: str) -> str:
        """Key the translations of an engine are cached under."""
        return self._target() if engine == "deepl" else f"{self._target()}@local"

    def _local(self, texts: list[str], cache_keys: list[str] | None = None) -> list[str | None]:
        target = self.cache_target("local")
        out = self.local.translate(texts, self._target())
        for key, pt in zip(cache_keys or texts, out):
            if pt:
                self.store.put_translation(key, target, pt)
        return out

    def cached(self, text: str, engine: str) -> str | None:
        return self.store.get_translation(text, self.cache_target(engine))

    def translate_many(self, texts: list[str], engine: str) -> list[str | None]:
        """Local engine: one batch on the GPU (cache first). DeepL: use translate_now per line."""
        out = [self.cached(t, engine) for t in texts]
        missing = [i for i, pt in enumerate(out) if pt is None]
        if missing:
            for i, pt in zip(missing, self._local([texts[i] for i in missing])):
                out[i] = pt
        return out

    def translate_now(self, text: str, context: str = "", engine: str = "deepl") -> str | None:
        """Blocking translation; returns None when unavailable."""
        target = self._target()
        cached = self.cached(text, engine)
        if cached is not None:
            return cached
        if engine == "local":
            return self._local([text])[0]
        self._refresh_key_state()
        if self.state == "missing-key":
            return None
        body = {
            "text": [text],
            "source_lang": "EN",
            "target_lang": target,
            "formality": "prefer_less",
        }
        if context:
            body["context"] = context
        try:
            data = self._request("/v2/translate", body)
        except DeepLError as exc:
            log.warning("translation failed: %s", exc)
            self._set("error", str(exc))
            return None
        self._set("ok", None)
        out = data["translations"][0]["text"]
        self.store.put_translation(text, target, out)
        return out

    def translate_word(self, word: str, sentence: str, engine: str = "deepl") -> str | None:
        """A single word, translated in the sense it has in this sentence (DeepL) or alone (local)."""
        target = self._target()
        cache_key = f"{word}␟{sentence}"
        cached = self.cached(cache_key, engine)
        if cached is not None:
            return cached
        if engine == "local":
            out = self.local.translate_word(word, self._target())
            if out:
                self.store.put_translation(cache_key, self.cache_target("local"), out)
            return out
        self._refresh_key_state()
        if self.state == "missing-key":
            return None
        try:
            data = self._request(
                "/v2/translate",
                {"text": [word], "source_lang": "EN", "target_lang": target, "context": sentence},
            )
        except DeepLError as exc:
            self._set("error", str(exc))
            return None
        out = data["translations"][0]["text"]
        self.store.put_translation(cache_key, target, out)
        return out

    def translate(self, text: str, context: str, done: Callable[[str], None], engine: str = "deepl") -> Future:
        def job() -> None:
            result = self.translate_now(text, context, engine)
            if result:
                done(result)

        return self._pool.submit(job)
