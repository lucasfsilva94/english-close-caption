"""Entry point: `python -m ecc_companion [--no-tray]`."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import socket
import sys
import threading

from . import config, cuda_paths


def _setup_logging() -> None:
    handlers: list[logging.Handler] = [
        logging.FileHandler(config.log_dir() / "companion.log", encoding="utf-8"),
    ]
    if sys.stdout is not None:  # pythonw has no console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    # faster-whisper logs every decode; too noisy for live captions.
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)


def _port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex((config.HOST, config.PORT)) == 0


def _message_box(text: str) -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, text, "English CC", 0x40)


def main() -> int:
    parser = argparse.ArgumentParser(prog="ecc_companion")
    parser.add_argument("--no-tray", action="store_true", help="run in the console without a tray icon")
    args = parser.parse_args()

    _setup_logging()
    log = logging.getLogger("ecc_companion")

    if _port_in_use():
        log.error("port %d already in use: another copy is probably running", config.PORT)
        _message_box(f"O English CC já está rodando (porta {config.PORT} em uso).")
        return 1

    for path in cuda_paths.register():
        log.info("CUDA DLL dir: %s", path)

    from .server import CaptionServer
    from .store import Store
    from .transcriber import Engine
    from .translator import Translator

    config.ensure_user_config()
    store = Store(config.db_path())
    engine = Engine()
    translator = Translator(store)
    log.info("translator: %s", translator.info()["state"])
    server = CaptionServer(engine, translator, store)
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()

    def request_stop() -> None:
        loop.call_soon_threadsafe(stop.set)

    def serve() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.run(stop))

    server_thread = threading.Thread(target=serve, name="ws-server", daemon=True)
    server_thread.start()

    tray = None
    if not args.no_tray:
        from .tray import Tray

        tray = Tray(on_quit=request_stop)
        engine.on_state(lambda state: tray.set_state(state, engine.device.upper()))

    def load_model() -> None:
        try:
            engine.load()
            # Then the free local translator (default engine), so the first lines aren't kept waiting.
            translator.local.preload(translator.target())
        except Exception as exc:  # noqa: BLE001
            log.exception("could not load any model")
            engine.state = "error"
            if tray:
                tray.set_state("error", str(exc)[:60])

    threading.Thread(target=load_model, name="model-loader", daemon=True).start()

    if tray:
        tray.run()  # blocks until "Sair"
    else:
        try:
            server_thread.join()
        except KeyboardInterrupt:
            request_stop()
    server_thread.join(timeout=3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
