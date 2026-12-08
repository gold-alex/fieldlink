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
   "Larger" assumes the clock was right. When it was not, the backend says
   which epoch it holds and ``advance_epoch`` moves past it.

A reading stays in the outbox until the backend has answered for it. That is
what makes a dead zone a delay instead of a data loss, and it is also why the
backend must tolerate duplicates: if the response is lost, the reading is sent
again.
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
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


def _locked(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Store:
    def __init__(self, path: str | Path, *, max_outbox: int = DEFAULT_MAX_OUTBOX, now=time.time):
        self.path = str(path)
        self.max_outbox = max_outbox
        self._now = now
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # The agent samples on one thread and sends on another. One connection,
        # one lock: every public method below is a whole transaction under it.
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        # FULL: a reading that enqueue() returned for survives power loss. On
        # macOS a plain fsync only reaches the drive's cache, so ask for the
        # real thing there (a no-op elsewhere).
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA fullfsync=ON")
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
    @_locked
    def epoch(self) -> int:
        return int(self._get("epoch") or 0)

    @property
    @_locked
    def next_seq(self) -> int:
        return int(self._get("next_seq") or 0)

    @_locked
    def advance_epoch(self, above: int) -> int:
        """Move to an epoch newer than ``above``; the outbox and its seqs are kept.

        The epoch is the wall clock at the moment the store was created. If that
        clock was behind (a board with no RTC that booted before NTP answered),
        the backend already holds a newer epoch from an earlier life of this
        device and treats everything numbered from this one as stale. Seqs stay
        unique within the new epoch because the counter carries on from where it is.
        """
        target = max(above + 1, int(self._now()))
        if target > self.epoch:
            self._set("epoch", str(target))
        return self.epoch

    @_locked
    def get_setting(self, key: str, default: Any = None) -> Any:
        raw = self._get(f"setting:{key}")
        return default if raw is None else json.loads(raw)

    @_locked
    def set_setting(self, key: str, value: Any) -> None:
        self._set(f"setting:{key}", json.dumps(value))

    @_locked
    def clear_setting(self, key: str) -> None:
        self._db.execute("DELETE FROM meta WHERE key = ?", (f"setting:{key}",))

    # -- outbox -------------------------------------------------------------------
    @_locked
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

    @_locked
    def peek(self, limit: int) -> list[dict[str, Any]]:
        """Oldest unsent readings first: order of sampling is order of delivery."""
        rows = self._db.execute("SELECT reading FROM outbox ORDER BY seq LIMIT ?", (limit,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    @_locked
    def pending(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    @_locked
    def oldest_ts(self) -> int | None:
        row = self._db.execute("SELECT reading FROM outbox ORDER BY seq LIMIT 1").fetchone()
        return json.loads(row[0]).get("ts") if row else None

    @_locked
    def mark_attempt(self, seqs: list[int]) -> None:
        if not seqs:
            return
        # One statement, one commit: with synchronous=FULL each commit is a disk flush.
        marks = ",".join("?" * len(seqs))
        self._db.execute(f"UPDATE outbox SET attempts = attempts + 1 WHERE seq IN ({marks})", seqs)

    @_locked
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
            evicted = self._db.execute(
                "DELETE FROM dead WHERE seq NOT IN (SELECT seq FROM dead ORDER BY at_ms DESC, seq DESC LIMIT ?)",
                (MAX_DEAD,),
            ).rowcount
            if evicted > 0:
                # The table is a bounded keepsake, not an archive. What falls off it is counted.
                self._set("dead_evicted", str(int(self._get("dead_evicted") or 0) + evicted))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    @_locked
    def revive(self, seqs: list[int]) -> int:
        """Put dead-lettered readings back in the outbox. Returns how many came back.

        For when the verdict that condemned them turns out to have been about
        the request, not about them."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            revived = 0
            for seq in seqs:
                revived += self._db.execute(
                    "INSERT OR IGNORE INTO outbox (seq, reading) SELECT seq, reading FROM dead WHERE seq = ?",
                    (seq,),
                ).rowcount
                self._db.execute("DELETE FROM dead WHERE seq = ?", (seq,))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return revived

    @_locked
    def dead_letters(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT seq, reading, reason, at_ms FROM dead ORDER BY at_ms DESC, seq DESC LIMIT ?", (limit,)
        ).fetchall()
        return [{"seq": r[0], "reading": json.loads(r[1]), "reason": r[2], "at_ms": r[3]} for r in rows]

    @_locked
    def stats(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "next_seq": self.next_seq,
            "pending": self.pending(),
            "dead": self._db.execute("SELECT COUNT(*) FROM dead").fetchone()[0],
            "dropped": int(self._get("dropped") or 0),
            "dead_evicted": int(self._get("dead_evicted") or 0),
        }

    @_locked
    def close(self) -> None:
        self._db.close()
