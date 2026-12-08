"""Unit tests for hippocampus.storage.wal."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest


class _FakeConn:
    def __init__(self, journal_modes: list[str], set_outcomes: list[object]) -> None:
        self._modes = list(journal_modes)
        self._set_outcomes = list(set_outcomes)
        self.statements: list[str] = []

    def execute(self, sql: str):
        self.statements.append(sql)
        if sql.startswith("PRAGMA busy_timeout"):
            return SimpleNamespace(fetchone=lambda: (5000,))
        if sql == "PRAGMA journal_mode":
            mode = self._modes.pop(0)
            if isinstance(mode, Exception):
                raise mode
            return SimpleNamespace(fetchone=lambda m=mode: (m,))
        if sql == "PRAGMA journal_mode = WAL":
            outcome = self._set_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return SimpleNamespace(fetchone=lambda: ("wal",))
        raise AssertionError(f"Unexpected SQL: {sql}")


def test_enable_wal_skips_write_when_already_wal():
    from hippocampus.storage import wal

    conn = _FakeConn(journal_modes=["wal"], set_outcomes=[])
    wal.enable_wal(conn, busy_ms=2500)
    assert conn.statements == ["PRAGMA busy_timeout = 2500", "PRAGMA journal_mode"]


def test_enable_wal_switches_from_delete_to_wal():
    from hippocampus.storage import wal

    conn = _FakeConn(journal_modes=["delete"], set_outcomes=["wal"])
    wal.enable_wal(conn, busy_ms=5000)
    assert conn.statements == [
        "PRAGMA busy_timeout = 5000",
        "PRAGMA journal_mode",
        "PRAGMA journal_mode = WAL",
    ]


def test_enable_wal_retries_on_locked_then_succeeds(monkeypatch):
    from hippocampus.storage import wal

    sleeps: list[float] = []
    monkeypatch.setattr(wal.time, "sleep", sleeps.append)
    conn = _FakeConn(
        journal_modes=["delete", "delete", "wal"],
        set_outcomes=[sqlite3.OperationalError("database is locked"), "wal"],
    )
    wal.enable_wal(conn)
    assert len(sleeps) == 1
    assert sleeps[0] == wal.PAUSE


def test_enable_wal_raises_immediately_on_non_lock_error(monkeypatch):
    from hippocampus.storage import wal

    sleeps: list[float] = []
    monkeypatch.setattr(wal.time, "sleep", sleeps.append)
    conn = _FakeConn(
        journal_modes=["delete"],
        set_outcomes=[sqlite3.OperationalError("disk I/O error")],
    )
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        wal.enable_wal(conn)
    assert sleeps == []


def test_enable_wal_raises_when_deadline_exceeded(monkeypatch):
    from hippocampus.storage import wal

    ticks = iter([0.0, 20.0])
    monkeypatch.setattr(wal.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(wal.time, "sleep", lambda _: None)
    conn = _FakeConn(
        journal_modes=["delete"],
        set_outcomes=[sqlite3.OperationalError("database is locked")],
    )
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        wal.enable_wal(conn)


def test_enable_wal_real_sqlite_file(tmp_path):
    from hippocampus.storage import wal

    db = tmp_path / "real.db"
    conn = sqlite3.connect(db)
    try:
        wal.enable_wal(conn, busy_ms=1000)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()
