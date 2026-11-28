"""WebSocket server the extension connects to.

Protocol (one connection = one captioned tab; the popup also opens short
connections just to read the status):

client -> server
  text   {"type": "start", "language": "auto" | "en", "episode": "host/path" | null}
  binary Int16 little-endian mono PCM at 16 kHz
  text   {"type": "episode", "episode": "..."}           tab moved to another episode
  text   {"type": "line-timed", "id": "l7", "vs": 812.4, "ve": 814.9}
  text   {"type": "get-transcript"}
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
  {"type": "language", "lang": "ja"}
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

PROTOCOL_VERSION = 2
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
