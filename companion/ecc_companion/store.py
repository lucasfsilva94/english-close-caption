"""SQLite cache: transcripts per episode (in video time) and translations."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS lines (
    id       INTEGER PRIMARY KEY,
    episode  TEXT NOT NULL,
    vs       REAL NOT NULL,          -- start, seconds of video time
    ve       REAL NOT NULL,          -- end
    en       TEXT NOT NULL,
    pt       TEXT,
    words    TEXT NOT NULL DEFAULT '[]',  -- [{"w","s","e"}] in video time
    created  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS lines_episode ON lines (episode, vs);

CREATE TABLE IF NOT EXISTS translations (
    src     TEXT NOT NULL,
    target  TEXT NOT NULL,
    text    TEXT NOT NULL,
    PRIMARY KEY (src, target)
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    # ---- transcripts -----------------------------------------------------
    def load_lines(self, episode: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, vs, ve, en, pt, words FROM lines WHERE episode = ? ORDER BY vs", (episode,)
            ).fetchall()
        return [
            {
                "id": f"c{row['id']}",
                "vs": row["vs"],
                "ve": row["ve"],
                "en": row["en"],
                "pt": row["pt"],
                "words": json.loads(row["words"]),
            }
            for row in rows
        ]

    def insert_line(self, episode: str, vs: float, ve: float, en: str, pt: str | None, words: list[dict]) -> int:
        with self._lock, self._db:
            # A line re-captured over the same span replaces the old one.
            self._db.execute(
                "DELETE FROM lines WHERE episode = ? AND vs < ? AND ve > ? AND (MIN(ve, ?) - MAX(vs, ?)) > 0.5 * (? - ?)",
                (episode, ve, vs, ve, vs, ve, vs),
            )
            cur = self._db.execute(
                "INSERT INTO lines (episode, vs, ve, en, pt, words, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (episode, vs, ve, en, pt, json.dumps(words), time.time()),
            )
            return int(cur.lastrowid)

    def set_pt(self, row_id: int, pt: str) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE lines SET pt = ? WHERE id = ?", (pt, row_id))

    # ---- translations ----------------------------------------------------
    def get_translation(self, src: str, target: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT text FROM translations WHERE src = ? AND target = ?", (src, target)
            ).fetchone()
        return row["text"] if row else None

    def put_translation(self, src: str, target: str, text: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO translations (src, target, text) VALUES (?, ?, ?)", (src, target, text)
            )
