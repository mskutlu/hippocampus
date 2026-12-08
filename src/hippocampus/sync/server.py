"""Self-hosted sync endpoint (V11): a dumb, append-only oplog.

    hippo sync serve --port 7879        # run on one always-on machine

Auth is one static bearer token (`sync_server_token` setting or
HIPPOCAMPUS_SYNC_TOKEN). The server speaks plain HTTP; put it behind
Tailscale or a TLS reverse proxy. Requires the `web` extra (FastAPI).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from hippocampus import config
from hippocampus.storage.wal import enable_wal

try:
    from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
    import uvicorn

    FASTAPI_AVAILABLE = True
except ImportError:  # pragma: no cover
    FASTAPI_AVAILABLE = False

PULL_CAP = 500
MAX_OPS_PER_PUSH = 1000
MAX_PUSH_BYTES = 10 * 1024 * 1024

_INITIALIZED_DBS: set[tuple[str, int]] = set()
_INIT_LOCK = threading.Lock()


def oplog_path() -> Path:
    return Path(os.environ.get("HIPPOCAMPUS_SYNC_DB") or (config.HIPPOCAMPUS_HOME / "sync.db"))


def server_token() -> str:
    token = (os.environ.get("HIPPOCAMPUS_SYNC_TOKEN") or config.get_setting("sync_server_token") or "").strip()
    if not token:
        raise RuntimeError("no sync token: run `hippo sync token` or set HIPPOCAMPUS_SYNC_TOKEN")
    return token


def generate_token() -> str:
    token = secrets.token_urlsafe(32)
    config.set_setting("sync_server_token", token)
    return token


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ops (
            seq         INTEGER PRIMARY KEY AUTOINCREMENT,
            device      TEXT NOT NULL,
            entity      TEXT NOT NULL,
            entity_id   TEXT NOT NULL,
            op          TEXT NOT NULL,
            payload     TEXT NOT NULL,
            updated_at  TEXT,
            received_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ops_device_seq ON ops(device, seq)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS devices (
            device        TEXT PRIMARY KEY,
            last_push_at  TEXT,
            last_pull_at  TEXT,
            last_pull_seq INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS device_tokens (
            device     TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            revoked_at TEXT
        )
        """
    )


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        enable_wal(conn)
        key = (str(path.resolve()), path.stat().st_ino)
        if key not in _INITIALIZED_DBS:
            with _INIT_LOCK:
                if key not in _INITIALIZED_DBS:
                    _ensure_schema(conn)
                    conn.commit()
                    _INITIALIZED_DBS.add(key)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def add_device_token(path: Path, device: str) -> str:
    """Issue (or rotate) a per-device bearer token, storing only its SHA-256 hash."""
    dev = (device or "").strip()
    if not dev:
        raise ValueError("device must be non-empty")
    tok = secrets.token_urlsafe(32)
    now = _now()
    with _connect(path) as conn:
        conn.execute(
            """
            INSERT INTO device_tokens(device, token_hash, created_at, revoked_at)
            VALUES (?, ?, ?, NULL)
            ON CONFLICT(device) DO UPDATE SET
                token_hash = excluded.token_hash,
                created_at = excluded.created_at,
                revoked_at = NULL
            """,
            (dev, _hash_token(tok), now),
        )
    return tok


def list_device_tokens(path: Path) -> list[dict[str, Any]]:
    """Return metadata for all device tokens ordered by device (never exposes hashes)."""
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT device, created_at, revoked_at FROM device_tokens ORDER BY device"
        ).fetchall()
    return [
        {
            "device": r["device"],
            "created_at": r["created_at"],
            "revoked_at": r["revoked_at"],
            "active": r["revoked_at"] is None,
        }
        for r in rows
    ]


def revoke_device_token(path: Path, device: str) -> bool:
    """Revoke an active device token; returns True if an active token was revoked."""
    dev = (device or "").strip()
    if not dev:
        return False
    now = _now()
    with _connect(path) as conn:
        cur = conn.execute(
            "UPDATE device_tokens SET revoked_at = ? WHERE device = ? AND revoked_at IS NULL",
            (now, dev),
        )
    return cur.rowcount > 0


def authenticate_token(
    path: Path,
    raw_token: str,
    shared_token: str,
    *,
    require_device_tokens: bool = False,
) -> tuple[bool, str | None]:
    """Validate a bearer token against active device tokens and (unless disabled) the shared token."""
    if not raw_token:
        return False, None
    tok_hash = _hash_token(raw_token)
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT device, token_hash FROM device_tokens WHERE revoked_at IS NULL"
        ).fetchall()
    matched_device: str | None = None
    for row in rows:
        if secrets.compare_digest(row["token_hash"], tok_hash):
            matched_device = row["device"]
    if matched_device is not None:
        return True, matched_device
    if not require_device_tokens and shared_token and secrets.compare_digest(raw_token, shared_token):
        return True, None
    return False, None


def _touch_device(conn: sqlite3.Connection, device: str, *, push: bool = False, pull_seq: int | None = None) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    conn.execute("INSERT OR IGNORE INTO devices(device) VALUES (?)", (device,))
    if push:
        conn.execute("UPDATE devices SET last_push_at = ? WHERE device = ?", (now, device))
    if pull_seq is not None:
        conn.execute("UPDATE devices SET last_pull_at = ?, last_pull_seq = ? WHERE device = ?", (now, pull_seq, device))


def backfill_devices(path: Path) -> None:
    """Seed the devices table from the oplog for servers created before it existed."""
    with _connect(path) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO devices(device, last_push_at)
            SELECT device, MAX(received_at) FROM ops GROUP BY device
            """
        )


def list_devices(path: Path) -> list[dict[str, Any]]:
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM devices ORDER BY device").fetchall()
    return [dict(r) for r in rows]


def append_ops(path: Path, device: str, ops: list[dict[str, Any]]) -> int:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with _connect(path) as conn:
        conn.executemany(
            "INSERT INTO ops(device, entity, entity_id, op, payload, updated_at, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (device, str(o.get("entity")), str(o.get("entity_id")), str(o.get("op")),
                 json.dumps(o.get("payload") or {}, ensure_ascii=False), o.get("updated_at"), now)
                for o in ops
            ],
        )
        _touch_device(conn, device, push=True)
        seq = conn.execute("SELECT MAX(seq) AS s FROM ops").fetchone()["s"]
    return int(seq or 0)


def read_ops(path: Path, since: int, exclude_device: str, limit: int = PULL_CAP) -> tuple[list[dict[str, Any]], int, bool]:
    with _connect(path) as conn:
        # Read ops and head_seq in one snapshot before releasing the read txn
        # so concurrent pushes cannot land between the two queries or cause a
        # WAL read-to-write lock upgrade conflict when _touch_device writes.
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT seq, device, entity, entity_id, op, payload, updated_at FROM ops WHERE seq > ? AND device != ? ORDER BY seq LIMIT ?",
            (since, exclude_device, limit + 1),
        ).fetchall()
        head = conn.execute("SELECT MAX(seq) AS s FROM ops").fetchone()["s"] or 0
        conn.execute("COMMIT")
        more = len(rows) > limit
        rows = rows[:limit]
        ops = [
            {"seq": r["seq"], "device": r["device"], "entity": r["entity"], "entity_id": r["entity_id"],
             "op": r["op"], "updated_at": r["updated_at"], "payload": json.loads(r["payload"])}
            for r in rows
        ]
        next_seq = ops[-1]["seq"] if ops else (since if more else int(head))
        _touch_device(conn, exclude_device, pull_seq=int(next_seq))
    return ops, int(next_seq), more


def create_app(*, token: str | None = None, db_path: Path | None = None) -> "FastAPI":
    if not FASTAPI_AVAILABLE:
        raise RuntimeError("sync server needs the web extra: uv pip install -e '.[web]'")
    if token is not None:
        expected = token
    elif config.get_setting("sync_require_device_tokens"):
        expected = (os.environ.get("HIPPOCAMPUS_SYNC_TOKEN") or config.get_setting("sync_server_token") or "").strip()
    else:
        expected = server_token()
    path = db_path or oplog_path()
    backfill_devices(path)
    app = FastAPI(title="Hippocampus sync", docs_url=None, redoc_url=None, openapi_url=None)

    def _authenticate_header(authorization: str | None) -> tuple[bool, str | None]:
        if not authorization or not authorization.startswith("Bearer "):
            return False, None
        raw_tok = authorization[7:]
        if not raw_tok:
            return False, None
        return authenticate_token(
            path,
            raw_tok,
            expected,
            require_device_tokens=bool(config.get_setting("sync_require_device_tokens")),
        )

    def auth(authorization: str | None = Header(default=None)) -> str | None:
        ok, bound_device = _authenticate_header(authorization)
        if not ok:
            raise HTTPException(status_code=401, detail="unauthorized")
        return bound_device

    @app.get("/v1/health")
    def health(authorization: str | None = Header(default=None)) -> dict:
        with _connect(path) as conn:
            head = conn.execute("SELECT MAX(seq) AS s FROM ops").fetchone()["s"] or 0
            devices = [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY device").fetchall()]
        resp: dict[str, Any] = {
            "ok": True,
            "head_seq": int(head),
            "devices": len(devices),
        }
        ok, _ = _authenticate_header(authorization)
        if ok:
            resp["device_status"] = [
                {**d, "behind": int(head) - int(d.get("last_pull_seq") or 0)} for d in devices
            ]
        return resp

    @app.post("/v1/push")
    async def push(request: Request, bound_device: str | None = Depends(auth)) -> dict:
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                if int(cl) > MAX_PUSH_BYTES:
                    raise HTTPException(status_code=413, detail="payload too large")
            except ValueError:
                pass
        raw = await request.body()
        if len(raw) > MAX_PUSH_BYTES:
            raise HTTPException(status_code=413, detail="payload too large")
        try:
            body = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="invalid json") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="device and ops required")
        if bound_device is not None and body.get("device") != bound_device:
            raise HTTPException(status_code=403, detail="device token mismatch")
        device = str(body.get("device") or "").strip()
        ops = body.get("ops") or []
        if not device or not isinstance(ops, list):
            raise HTTPException(status_code=400, detail="device and ops required")
        if len(ops) > MAX_OPS_PER_PUSH:
            raise HTTPException(status_code=413, detail="too many ops")
        seq = append_ops(path, device, ops) if ops else 0
        return {"accepted": len(ops), "seq": seq}

    @app.get("/v1/pull")
    def pull(
        since: int = Query(default=0, ge=0),
        device: str = Query(...),
        bound_device: str | None = Depends(auth),
    ) -> dict:
        if bound_device is not None and device != bound_device:
            raise HTTPException(status_code=403, detail="device token mismatch")
        ops, next_seq, more = read_ops(path, since, device)
        return {"ops": ops, "next_seq": next_seq, "more": more}

    @app.get("/v1/config", dependencies=[Depends(auth)])
    def get_config() -> dict:
        with _connect(path) as conn:
            row = conn.execute(
                "SELECT payload FROM ops WHERE entity = 'config' AND entity_id = 'projects' ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        return {"projects": json.loads(row["payload"]) if row else {}}

    from hippocampus import a2a

    if a2a.enabled():
        from hippocampus.a2a import hub, store

        hub.mount(app, auth, store.db_path(path))

    return app


def run(host: str = "127.0.0.1", port: int = 7879) -> None:
    app = create_app()
    uvicorn.run(app, host=host, port=port, log_level="info")
