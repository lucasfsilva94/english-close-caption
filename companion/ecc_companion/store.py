"""SQLite cache: transcripts per episode (in playlist time) and translations."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS lines (
    id       INTEGER PRIMARY KEY,
    episode  TEXT NOT NULL,
    vs       REAL NOT NULL,          -- start, seconds of playlist time
    ve       REAL NOT NULL,          -- end
    en       TEXT NOT NULL,
    pt       TEXT,
    words    TEXT NOT NULL DEFAULT '[]',  -- [{"w","s","e"}] in playlist time
    created  REAL NOT NULL,
    source   TEXT NOT NULL DEFAULT 'live'  -- 'look' (lookahead) or 'live'
);
CREATE INDEX IF NOT EXISTS lines_episode ON lines (episode, vs);

-- Playlist time ranges already transcribed ahead of time (silences included).
CREATE TABLE IF NOT EXISTS coverage (
    episode  TEXT NOT NULL,
    s        REAL NOT NULL,
    e        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS coverage_episode ON coverage (episode);

-- Per-episode facts; offset = playlist time - video time (from calibration),
-- look_version = lookahead recipe the saved transcript was made with.
CREATE TABLE IF NOT EXISTS episodes (
    episode  TEXT PRIMARY KEY,
    clock_offset  REAL,
    look_version  INTEGER NOT NULL DEFAULT 0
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
            self._migrate()

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        has_lines = self._db.execute("SELECT name FROM sqlite_master WHERE name = 'lines'").fetchone() is not None
        if has_lines and version < 2:
            # v1 mixed video-time (live) and playlist-time (lookahead) lines with no
            # way to tell them apart. Saved captions are cheap to redo; the
            # translation cache and the vocabulary are kept.
            log.warning("database v%d: clearing saved captions from older versions", version)
            for table in ("lines", "coverage", "episodes"):
                self._db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 - fixed names
        self._db.executescript(SCHEMA)
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(episodes)")}
        if "look_version" not in columns:  # v2 -> v3
            self._db.execute("ALTER TABLE episodes ADD COLUMN look_version INTEGER NOT NULL DEFAULT 0")
        self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._db.commit()

    # ---- transcripts -----------------------------------------------------
    def load_lines(self, episode: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, vs, ve, en, pt, words, source FROM lines WHERE episode = ? ORDER BY vs", (episode,)
            ).fetchall()
            covered = self._db.execute("SELECT s, e FROM coverage WHERE episode = ?", (episode,)).fetchall()

        def inside_coverage(vs: float, ve: float) -> bool:
            return any(c["s"] - 0.5 <= vs and ve <= c["e"] + 0.5 for c in covered)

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
            # Where the lookahead has been, its lines are the ones to trust.
            if row["source"] == "look" or not inside_coverage(row["vs"], row["ve"])
        ]

    def insert_line(
        self,
        episode: str,
        vs: float,
        ve: float,
        en: str,
        pt: str | None,
        words: list[dict],
        source: str = "live",
    ) -> int:
        with self._lock, self._db:
            # A line re-captured over the same span replaces the old one; a
            # lookahead line also replaces any live line it touches. A live line
            # never replaces a lookahead one (those are the better transcript).
            self._db.execute(
                "DELETE FROM lines WHERE episode = ? AND vs < ? AND ve > ? AND ("
                " ((MIN(ve, ?) - MAX(vs, ?)) > 0.5 * (? - ?) AND (? = 'look' OR source = 'live'))"
                " OR (? = 'look' AND source = 'live' AND (MIN(ve, ?) - MAX(vs, ?)) > 0.3))",
                (episode, ve, vs, ve, vs, ve, vs, source, source, ve, vs),
            )
            cur = self._db.execute(
                "INSERT INTO lines (episode, vs, ve, en, pt, words, created, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (episode, vs, ve, en, pt, json.dumps(words), time.time(), source),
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

    def lookahead_version(self, episode: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT look_version FROM episodes WHERE episode = ?", (episode,)).fetchone()
        return 0 if row is None else int(row["look_version"])

    def reset_lookahead(self, episode: str, version: int) -> None:
        """Forget an episode's lookahead transcript (made by an older recipe)."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM lines WHERE episode = ? AND source = 'look'", (episode,))
            self._db.execute("DELETE FROM coverage WHERE episode = ?", (episode,))
            self._db.execute(
                "INSERT INTO episodes (episode, look_version) VALUES (?, ?)"
                " ON CONFLICT(episode) DO UPDATE SET look_version = excluded.look_version",
                (episode, version),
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
