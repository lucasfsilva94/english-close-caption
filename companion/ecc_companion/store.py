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

-- Video time ranges already transcribed ahead of time (silences included).
CREATE TABLE IF NOT EXISTS coverage (
    episode  TEXT NOT NULL,
    s        REAL NOT NULL,
    e        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS coverage_episode ON coverage (episode);

-- Per-episode facts; offset = playlist time - video time (from calibration).
CREATE TABLE IF NOT EXISTS episodes (
    episode  TEXT PRIMARY KEY,
    clock_offset  REAL
);

-- Words saved by clicking them in a caption.
CREATE TABLE IF NOT EXISTS vocab (
    id           INTEGER PRIMARY KEY,
    word         TEXT NOT NULL,
    word_pt      TEXT,
    sentence     TEXT NOT NULL,
    sentence_pt  TEXT,
    episode      TEXT,
    vs           REAL,
    created      REAL NOT NULL
);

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

    # ---- clock offset ----------------------------------------------------
    def get_offset(self, episode: str) -> float | None:
        with self._lock:
            row = self._db.execute("SELECT clock_offset FROM episodes WHERE episode = ?", (episode,)).fetchone()
        return None if row is None else row["clock_offset"]

    def set_offset(self, episode: str, offset: float) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO episodes (episode, clock_offset) VALUES (?, ?)"
                " ON CONFLICT(episode) DO UPDATE SET clock_offset = excluded.clock_offset",
                (episode, offset),
            )

    # ---- lookahead coverage ----------------------------------------------
    def load_coverage(self, episode: str) -> list[tuple[float, float]]:
        with self._lock:
            rows = self._db.execute("SELECT s, e FROM coverage WHERE episode = ? ORDER BY s", (episode,)).fetchall()
        return [(row["s"], row["e"]) for row in rows]

    def save_coverage(self, episode: str, ranges: list[tuple[float, float]]) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM coverage WHERE episode = ?", (episode,))
            self._db.executemany(
                "INSERT INTO coverage (episode, s, e) VALUES (?, ?, ?)", [(episode, s, e) for s, e in ranges]
            )

    # ---- vocabulary ------------------------------------------------------
    def save_word(self, item: dict) -> int:
        with self._lock, self._db:
            # Same word from the same sentence only once.
            existing = self._db.execute(
                "SELECT id FROM vocab WHERE lower(word) = lower(?) AND sentence = ?", (item["word"], item["sentence"])
            ).fetchone()
            if existing:
                return int(existing["id"])
            cur = self._db.execute(
                "INSERT INTO vocab (word, word_pt, sentence, sentence_pt, episode, vs, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item["word"],
                    item.get("word_pt"),
                    item["sentence"],
                    item.get("sentence_pt"),
                    item.get("episode"),
                    item.get("vs"),
                    time.time(),
                ),
            )
            return int(cur.lastrowid)

    def list_words(self, limit: int = 50) -> tuple[int, list[dict]]:
        with self._lock:
            count = self._db.execute("SELECT COUNT(*) AS n FROM vocab").fetchone()["n"]
            rows = self._db.execute(
                "SELECT id, word, word_pt, sentence, sentence_pt, episode, vs, created FROM vocab"
                " ORDER BY created DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return int(count), [dict(row) for row in rows]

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
