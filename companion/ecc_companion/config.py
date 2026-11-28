"""Settings and paths for the companion app."""

from __future__ import annotations

import os
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8765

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
