"""Settings and paths for the companion app."""

from __future__ import annotations

import json
import os
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(os.environ.get("ECC_PORT", "8765"))  # the extension expects 8765

SAMPLE_RATE = 16000

# Whisper model used for English dub transcription.
MODEL_NAME = os.environ.get("ECC_MODEL", "large-v3-turbo")
# Used only if the GPU can't be initialised.
CPU_FALLBACK_MODEL = "small.en"


def app_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    path = Path(base) / "EnglishCC"
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_dir() -> Path:
    path = app_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return app_dir() / "english-cc.sqlite3"


# ---- user settings (config.json, edited by hand) ---------------------------

DEFAULT_USER_CONFIG = {
    "deepl_api_key": "",
    "target_lang": "PT-BR",
}


def config_path() -> Path:
    return app_dir() / "config.json"


def ensure_user_config() -> Path:
    path = config_path()
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_USER_CONFIG, indent=2), encoding="utf-8")
    return path


_cache: tuple[float, dict] | None = None


def user_config() -> dict:
    """Reads config.json, re-reading it whenever the file changes."""
    global _cache
    path = ensure_user_config()
    mtime = path.stat().st_mtime
    if _cache is None or _cache[0] != mtime:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            data = {}
        _cache = (mtime, {**DEFAULT_USER_CONFIG, **data})
    return _cache[1]
