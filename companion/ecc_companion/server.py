"""WebSocket server the extension's offscreen document connects to.

Protocol (one connection = one captioned tab):

client -> server
  text   {"type": "start", "language": "auto" | "en", "sampleRate": 16000}
  binary Int16 little-endian mono PCM at 16 kHz
  text   {"type": "stop"}

server -> client
  {"type": "hello", "version": 1, "state": "loading" | "ready", "model": ..., "device": ...}
  {"type": "status", "state": "ready", ...}
  {"type": "partial", "id": n, "start": t, "text": "..."}       (text "" clears it)
  {"type": "final", "id": n, "start": t, "end": t, "text": "...", "words": [{"w","s","e"}]}
  {"type": "language", "lang": "ja"}
  {"type": "error", "message": "..."}
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from . import config
from .transcriber import Engine, StreamSession

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
# Only browser extensions may connect; this keeps random web pages from
# streaming audio into (or reading captions from) the local app.
ALLOWED_ORIGINS = [re.compile(r"chrome-extension://[a-p]{32}")]


class CaptionServer:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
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
        session: StreamSession | None = None
        self.clients += 1
        log.info("client connected (%d)", self.clients)

        async def send(message: dict) -> None:
            try:
                await ws.send(json.dumps(message))
            except ConnectionClosed:
                pass

        def emit(message: dict) -> None:  # called from worker threads
            asyncio.run_coroutine_threadsafe(send(message), loop)

        def on_state(_state: str) -> None:
            emit({"type": "status", **self._engine_info()})

        self.engine.on_state(on_state)
        await send({"type": "hello", "version": PROTOCOL_VERSION, **self._engine_info()})

        try:
            async for message in ws:
                if isinstance(message, bytes):
                    if session is not None:
                        session.feed(message)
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
                    session = StreamSession(self.engine, emit, language=msg.get("language", "auto"))
                    log.info("session started (language=%s)", msg.get("language", "auto"))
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
