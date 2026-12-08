"""Durable device state: the sequence counter and the outbox of unsent readings.

One SQLite file. Two guarantees the backend's dedupe logic relies on:

1. ``seq`` never repeats within an ``epoch``. The counter is advanced in the
   same transaction that stores the reading, so a crash between "took a seq"
   and "saved the reading" cannot happen. A power cut mid-write loses at most
   the reading being written, never the counter.

2. If the file itself is lost (new SD card, factory reset) the device cannot
   know its old counter. A new file gets a new ``epoch`` (creation time in
   unix seconds), which is larger than any earlier one, so the backend sees
   "new epoch, seq starts over" rather than "seq 0 again: duplicate, drop".

A reading stays in the outbox until the backend has answered for it. That is
what makes a dead zone a delay instead of a data loss, and it is also why the
backend must tolerate duplicates: if the response is lost, the reading is sent
again.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY,
    reading TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dead (
    seq INTEGER PRIMARY KEY,
    reading TEXT NOT NULL,
    reason TEXT NOT NULL,
    at_ms INTEGER NOT NULL
);
"""

DEFAULT_MAX_OUTBOX = 50_000  # ~6 days at one reading per 10 s; ~6 MB on disk
MAX_DEAD = 1_000


class Store:
    def __init__(self, path: str | Path, *, max_outbox: int = DEFAULT_MAX_OUTBOX, now=time.time):
        self.path = str(path)
        self.max_outbox = max_outbox
        self._now = now
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        # FULL: a reading that enqueue() returned for survives power loss.
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(SCHEMA)
        self._db.execute("BEGIN IMMEDIATE")
        if self._get("epoch") is None:
            self._set("epoch", str(int(self._now())))
            self._set("next_seq", "0")
        self._db.execute("COMMIT")

    # -- meta -------------------------------------------------------------------
    def _get(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @property
    def epoch(self) -> int:
        return int(self._get("epoch") or 0)

    @property
    def next_seq(self) -> int:
        return int(self._get("next_seq") or 0)

    def get_setting(self, key: str, default: Any = None) -> Any:
        raw = self._get(f"setting:{key}")
        return default if raw is None else json.loads(raw)

    def set_setting(self, key: str, value: Any) -> None:
        self._set(f"setting:{key}", json.dumps(value))

    # -- outbox -------------------------------------------------------------------
    def enqueue(self, reading: dict[str, Any]) -> dict[str, Any]:
        """Assign the next seq to ``reading`` (anything but seq) and persist it."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            seq = self.next_seq
            stored = {"seq": seq, **reading}
            self._db.execute(
                "INSERT INTO outbox (seq, reading) VALUES (?, ?)",
                (seq, json.dumps(stored, separators=(",", ":"))),
            )
            self._set("next_seq", str(seq + 1))
            overflow = self.pending() - self.max_outbox
            if overflow > 0:
                # Storage is finite. Dropping the oldest keeps the device useful
                # when it comes back; the backend will report the range as lost.
                self._db.execute(
                    "DELETE FROM outbox WHERE seq IN (SELECT seq FROM outbox ORDER BY seq LIMIT ?)",
                    (overflow,),
                )
                self._set("dropped", str(int(self._get("dropped") or 0) + overflow))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return stored

    def peek(self, limit: int) -> list[dict[str, Any]]:
        """Oldest unsent readings first: order of sampling is order of delivery."""
        rows = self._db.execute("SELECT reading FROM outbox ORDER BY seq LIMIT ?", (limit,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def pending(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def oldest_ts(self) -> int | None:
        row = self._db.execute("SELECT reading FROM outbox ORDER BY seq LIMIT 1").fetchone()
        return json.loads(row[0]).get("ts") if row else None

    def mark_attempt(self, seqs: list[int]) -> None:
        self._db.executemany("UPDATE outbox SET attempts = attempts + 1 WHERE seq = ?", [(s,) for s in seqs])

    def settle(self, delivered: list[int], dead: dict[int, str] | None = None) -> None:
        """The backend answered for these: remove them; keep rejected ones for inspection."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for seq, reason in (dead or {}).items():
                self._db.execute(
                    "INSERT OR REPLACE INTO dead (seq, reading, reason, at_ms) "
                    "SELECT seq, reading, ?, ? FROM outbox WHERE seq = ?",
                    (reason, int(self._now() * 1000), seq),
                )
            self._db.executemany(
                "DELETE FROM outbox WHERE seq = ?", [(s,) for s in [*delivered, *(dead or {})]]
            )
            self._db.execute(
                "DELETE FROM dead WHERE seq NOT IN (SELECT seq FROM dead ORDER BY at_ms DESC, seq DESC LIMIT ?)",
                (MAX_DEAD,),
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def dead_letters(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT seq, reading, reason, at_ms FROM dead ORDER BY at_ms DESC, seq DESC LIMIT ?", (limit,)
        ).fetchall()
        return [{"seq": r[0], "reading": json.loads(r[1]), "reason": r[2], "at_ms": r[3]} for r in rows]

    def stats(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "next_seq": self.next_seq,
            "pending": self.pending(),
            "dead": self._db.execute("SELECT COUNT(*) FROM dead").fetchone()[0],
            "dropped": int(self._get("dropped") or 0),
        }

    def close(self) -> None:
        self._db.close()
