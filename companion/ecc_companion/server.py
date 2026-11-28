"""WebSocket server the extension connects to.

Protocol (one connection = one captioned tab; the popup also opens short
connections just to read the status):

client -> server
  text   {"type": "start", "language": "auto" | "en", "episode": "host/path" | null}
  binary Int16 little-endian mono PCM at 16 kHz
  text   {"type": "episode", "episode": "..."}           tab moved to another episode
  text   {"type": "line-timed", "id": "l7", "vs": 812.4, "ve": 814.9}
  text   {"type": "get-transcript"}
  text   {"type": "stream", "url": "https://…/master.m3u8", "headers": {"Referer": …}}   HLS seen in the tab
  text   {"type": "playhead", "t": 812.4, "playing": true, "rate": 1.0}
  text   {"type": "lookahead-status"}
  text   {"type": "lookup", "word", "sentence"}                 translate one word in context
  text   {"type": "translate-mode", "engine": "local" | "deepl", "all": false}
                                                                local (default) translates every line on the
                                                                GPU; DeepL only on request unless all=true
  text   {"type": "translate-line", "id", "en", "context"}      Portuguese for one line, on request
  text   {"type": "save-word", "word", "word_pt", "sentence", "sentence_pt", "episode", "vs"}
  text   {"type": "vocab-list", "limit": 50}
  text   {"type": "usage"}
  text   {"type": "stop"}

server -> client
  {"type": "hello", "version": 2, "state", "model", "device", "warning", "translator": {...}}
  {"type": "status", "state", "model", "device", "warning"}
  {"type": "translator", "state": "ok" | "missing-key" | "error", "message", "target"}
  {"type": "partial", "id": "l7", "start", "now", "text"}         (text "" clears it)
  {"type": "final", "id": "l7", "start", "end", "now", "text", "words": [{"w","s","e"}]}
  {"type": "translation", "id": "l7" | "c42", "pt": "..."}
  {"type": "transcript", "episode", "lines": [{"id": "c42", "vs", "ve", "en", "pt", "words"}]}
  {"type": "lines", "episode", "lines": [...]}                    new lookahead lines (same shape)
  {"type": "offset", "episode", "offset": 1.23}                   playlist time = video time + offset
  (line times in "transcript"/"lines" are playlist time; "transcript" also carries "offset",
   null while the clocks haven't been matched yet)
  {"type": "lookahead", "state": "idle|starting|running|done|error|not-english", "message",
   "duration", "done", "covered": [[s, e], ...]}
  {"type": "language", "lang": "ja"}
  {"type": "lookup-result", "word", "sentence", "pt": "..." | null}
  {"type": "saved-word", "id", "word", "count"}
  {"type": "vocab", "count", "items": [{id, word, word_pt, sentence, sentence_pt, episode, vs, created}]}
  {"type": "usage", "count", "limit"} | {"type": "usage", "count": null}
  {"type": "error", "message": "..."}

Stream times ("start", "end", "now") are seconds since "start"; "vs"/"ve" are
video time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from . import config
from .session import CaptionSession
from .store import Store
from .transcriber import Engine
from .translator import Translator

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 10
# Only browser extensions may connect; this keeps random web pages from
# streaming audio into (or reading captions from) the local app.
ALLOWED_ORIGINS = [re.compile(r"chrome-extension://[a-p]{32}")]


class CaptionServer:
    def __init__(self, engine: Engine, translator: Translator, store: Store) -> None:
        self.engine = engine
        self.translator = translator
        self.store = store
        self.clients = 0

    def _engine_info(self) -> dict:
        return {
            "state": self.engine.state,
            "model": self.engine.model_name,
            "device": self.engine.device,
            "warning": self.engine.error,
        }

    async def handler(self, ws: ServerConnection) -> None:
        loop = asyncio.get_running_loop()
        session: CaptionSession | None = None
        translate_all = False  # extension settings: DeepL only on request by default
        pt_engine = "local"
        pending: set[asyncio.Task] = set()  # lookups in flight (keeps them referenced)
        self.clients += 1
        log.info("client connected (%d)", self.clients)

        async def send(message: dict) -> None:
            try:
                await ws.send(json.dumps(message, ensure_ascii=False))
            except ConnectionClosed:
                pass

        def emit(message: dict) -> None:  # called from worker threads
            asyncio.run_coroutine_threadsafe(send(message), loop)

        def on_state(_state: str) -> None:
            emit({"type": "status", **self._engine_info()})

        self.engine.on_state(on_state)
        unsubscribe_translator = self.translator.on_change(lambda info: emit({"type": "translator", **info}))
        await send(
            {
                "type": "hello",
                "version": PROTOCOL_VERSION,
                **self._engine_info(),
                "translator": self.translator.info(),
            }
        )

        try:
            async for message in ws:
                if isinstance(message, bytes):
                    if session is not None:
                        session.stream.feed(message)
                    continue
                try:
                    msg = json.loads(message)
                except json.JSONDecodeError:
                    await send({"type": "error", "message": "invalid JSON"})
                    continue
                kind = msg.get("type")
                if kind == "start":
                    if session is not None:
                        session.close()
                    session = CaptionSession(
                        self.engine,
                        self.translator,
                        self.store,
                        emit,
                        language=msg.get("language", "auto"),
                        episode=msg.get("episode") or None,
                        translate_all=translate_all,
                        pt_engine=pt_engine,
                    )
                    log.info("session started (language=%s, episode=%s)", msg.get("language"), msg.get("episode"))
                    await loop.run_in_executor(None, session.send_transcript)
                elif kind == "episode" and session is not None:
                    await loop.run_in_executor(None, session.set_episode, msg.get("episode") or None)
                elif kind == "get-transcript" and session is not None:
                    await loop.run_in_executor(None, session.send_transcript)
                elif kind == "line-timed" and session is not None:
                    try:
                        vs, ve = float(msg["vs"]), float(msg["ve"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    await loop.run_in_executor(None, session.line_timed, str(msg.get("id")), vs, ve)
                elif kind == "stream" and session is not None:
                    url = str(msg.get("url") or "")
                    headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
                    text = msg.get("text") if isinstance(msg.get("text"), str) else None
                    if url.startswith(("http://", "https://")):
                        await loop.run_in_executor(None, session.start_lookahead, url, headers, text)
                elif kind == "dump" and session is not None:
                    try:
                        folder = await loop.run_in_executor(None, session.dump, str(msg.get("note") or ""))
                        await send({"type": "dumped", "folder": folder, "error": None})
                    except Exception as exc:  # noqa: BLE001
                        log.exception("debug dump failed")
                        await send({"type": "dumped", "folder": None, "error": str(exc)[:200]})
                elif kind == "diagnostic":
                    requests = [str(r)[:200] for r in (msg.get("requests") or [])][:60]
                    log.warning("no HLS playlist found in the tab; its last %d requests:", len(requests))
                    for line in requests:
                        log.warning("  %s", line)
                elif kind == "playhead" and session is not None:
                    try:
                        session.set_playhead(float(msg["t"]), bool(msg.get("playing")), float(msg.get("rate") or 1))
                    except (KeyError, TypeError, ValueError):
                        continue
                elif kind == "lookahead-status" and session is not None:
                    await send(session.lookahead_status())
                elif kind == "translate-mode":
                    translate_all = bool(msg.get("all"))
                    pt_engine = "deepl" if msg.get("engine") == "deepl" else "local"
                    if session is not None:
                        await loop.run_in_executor(None, session.set_translate_mode, translate_all, pt_engine)
                elif kind == "translate-line" and session is not None:
                    en = str(msg.get("en") or "").strip()[:500]
                    if en:  # not awaited: DeepL takes a moment, keep reading messages
                        loop.run_in_executor(
                            None, session.translate_line, str(msg.get("id") or ""), en, str(msg.get("context") or "")[:1000]
                        )
                elif kind == "lookup":
                    word = str(msg.get("word") or "").strip()[:64]
                    sentence = str(msg.get("sentence") or "")[:500]

                    async def lookup(word: str = word, sentence: str = sentence, engine: str = pt_engine) -> None:
                        pt = await loop.run_in_executor(None, self.translator.translate_word, word, sentence, engine)
                        await send({"type": "lookup-result", "word": word, "sentence": sentence, "pt": pt})

                    if word:  # in the background: the first local lookup may wait for the model download
                        pending.add(task := asyncio.create_task(lookup()))
                        task.add_done_callback(pending.discard)
                    else:
                        await send({"type": "lookup-result", "word": word, "sentence": sentence, "pt": None})
                elif kind == "save-word":
                    item = {k: msg.get(k) for k in ("word", "word_pt", "sentence", "sentence_pt", "episode", "vs")}
                    if item["word"] and item["sentence"]:
                        row_id = await loop.run_in_executor(None, self.store.save_word, item)
                        count, _ = await loop.run_in_executor(None, self.store.list_words, 0)
                        await send({"type": "saved-word", "id": row_id, "word": item["word"], "count": count})
                elif kind == "vocab-list":
                    count, items = await loop.run_in_executor(None, self.store.list_words, int(msg.get("limit") or 50))
                    await send({"type": "vocab", "count": count, "items": items})
                elif kind == "usage":
                    usage = await loop.run_in_executor(None, self.translator.usage)
                    await send({"type": "usage", **(usage or {"count": None, "limit": None})})
                elif kind == "stop":
                    if session is not None:
                        session.close()
                        session = None
                    log.info("session stopped")
                elif kind == "ping":
                    await send({"type": "pong"})
        except ConnectionClosed:
            pass
        finally:
            if session is not None:
                session.close()
            unsubscribe_translator()
            try:
                self.engine._listeners.remove(on_state)
            except ValueError:
                pass
            self.clients -= 1
            log.info("client disconnected (%d)", self.clients)

    async def run(self, stop: asyncio.Event) -> None:
        async with serve(
            self.handler,
            config.HOST,
            config.PORT,
            origins=ALLOWED_ORIGINS,
            max_size=2**20,
        ):
            log.info("listening on ws://%s:%d", config.HOST, config.PORT)
            await stop.wait()
