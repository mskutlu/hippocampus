"""Switch a sqlite connection to WAL without tripping over concurrent connects."""

from __future__ import annotations

import sqlite3
import time

DEADLINE = 15.0
PAUSE = 0.1


def enable_wal(conn: sqlite3.Connection, busy_ms: int = 10000) -> None:
    """Switch `conn` to WAL mode, retrying transient SQLITE_BUSY/locked errors."""
    conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")
    give_up = time.monotonic() + DEADLINE
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            if row is not None and str(row[0]).lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() > give_up:
                raise
            time.sleep(PAUSE)
