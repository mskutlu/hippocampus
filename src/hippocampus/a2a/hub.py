"""Hub endpoints: one dispatcher shared by the FastAPI routes and the local transport."""

# No `from __future__ import annotations`: FastAPI resolves the endpoint annotations at runtime.
import asyncio
import threading
import time
from pathlib import Path
from typing import Any, Callable

from hippocampus.a2a import store
from hippocampus.a2a.store import A2AError

_NOTIFIERS: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_NOTIFY_LOCK = threading.Lock()


def _notify(db: Path) -> None:
    """Wake all async inbox long-poll waiters for `db`."""
    key = str(db.resolve())
    with _NOTIFY_LOCK:
        waiters = list(_NOTIFIERS.get(key) or ())
    for loop, ev in waiters:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass


def _register_waiter(db: Path, loop: asyncio.AbstractEventLoop) -> asyncio.Event:
    """Register an asyncio.Event waiter on `loop` for messages arriving at `db`."""
    ev = asyncio.Event()
    key = str(db.resolve())
    with _NOTIFY_LOCK:
        _NOTIFIERS.setdefault(key, []).append((loop, ev))
    return ev


def _unregister_waiter(db: Path, loop: asyncio.AbstractEventLoop, ev: asyncio.Event) -> None:
    """Remove a previously registered long-poll waiter."""
    key = str(db.resolve())
    with _NOTIFY_LOCK:
        waiters = _NOTIFIERS.get(key)
        if not waiters:
            return
        remaining = [(l, e) for l, e in waiters if not (l is loop and e is ev)]
        if remaining:
            _NOTIFIERS[key] = remaining
        else:
            _NOTIFIERS.pop(key, None)


def _int(value: Any, name: str, default: int) -> int:
    try:
        return int(value if value not in (None, "") else default)
    except (TypeError, ValueError):
        raise A2AError(400, f"{name} must be an integer")


def _send(db: Path, q: dict, body: dict, bound_device: str | None = None) -> dict:
    sender = str(body.get("from") or "")
    if bound_device is not None:
        sender_device = store.base_address(sender).partition("@")[2]
        if sender_device != bound_device:
            raise A2AError(403, "sender device mismatch")
    # body["hop"], if present, is ignored: the store computes it.
    res = store.send(
        db, sender=sender, to=str(body.get("to") or ""), content=str(body.get("content") or ""),
        msg_id=str(body.get("msg_id") or ""), thread_id=body.get("thread_id") or None, in_reply_to=body.get("in_reply_to") or None,
        auto=body.get("auto") is True,
    )
    _notify(db)
    return res


def _inbox(db: Path, q: dict, body: dict) -> dict:
    return store.inbox(db, q.get("address", ""), _int(q.get("since"), "since", 0), _int(q.get("wait"), "wait", 0),
                       responder=str(q.get("responder") or "") == "1")


def _ack(db: Path, q: dict, body: dict) -> dict:
    ids = body.get("msg_ids")
    if not isinstance(ids, list):
        raise A2AError(400, "msg_ids required")
    return {"acked": store.ack(db, str(body.get("address") or ""), [str(i) for i in ids])}


def _pause(paused: bool) -> Callable[[Path, dict, dict], dict]:
    def handler(db: Path, q: dict, body: dict) -> dict:
        store.set_paused(db, paused)
        _notify(db)
        return {"paused": paused}
    return handler


HANDLERS: dict[tuple[str, str], Callable[[Path, dict, dict], dict]] = {
    ("POST", "/v1/a2a/send"): _send,
    ("GET", "/v1/a2a/inbox"): _inbox,
    ("POST", "/v1/a2a/ack"): _ack,
    ("GET", "/v1/a2a/agents"): lambda db, q, b: {"agents": store.agents(db)},
    ("POST", "/v1/a2a/pause"): _pause(True),
    ("POST", "/v1/a2a/resume"): _pause(False),
    ("GET", "/v1/a2a/audit"): lambda db, q, b: {"audit": store.audit(db, _int(q.get("limit"), "limit", 100))},
}


def dispatch(
    db: Path,
    method: str,
    route: str,
    query: dict | None = None,
    body: dict | None = None,
    *,
    bound_device: str | None = None,
) -> dict:
    if (method, route) == ("POST", "/v1/a2a/send"):
        return _send(db, query or {}, body or {}, bound_device=bound_device)
    handler = HANDLERS.get((method, route))
    if handler is None:
        raise A2AError(404, f"no route {method} {route}")
    return handler(db, query or {}, body or {})


def mount(app, auth, db: Path) -> None:
    """Register the /v1/a2a/* routes. Called only when a2a is enabled."""
    from fastapi import Body, Depends, HTTPException, Request

    def send_endpoint(
        request: Request,
        body: dict = Body(default=None),
        bound_device: str | None = Depends(auth),
    ) -> dict:
        try:
            return dispatch(db, "POST", "/v1/a2a/send", dict(request.query_params), body, bound_device=bound_device)
        except A2AError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.reason)

    async def inbox_endpoint(request: Request) -> dict:
        q = dict(request.query_params)
        try:
            address = q.get("address", "")
            if not store.ADDRESS_RE.match(address or ""):
                raise A2AError(400, f"bad address: {address!r}")
            since = _int(q.get("since"), "since", 0)
            wait = max(0, min(_int(q.get("wait"), "wait", 0), 25))
            responder = str(q.get("responder") or "") == "1"
            if wait <= 0:
                return await asyncio.to_thread(
                    store.inbox_once, db, address, since, responder=responder, touch_presence=True
                )
            loop = asyncio.get_running_loop()
            ev = _register_waiter(db, loop)
            try:
                deadline = time.monotonic() + wait
                first = True
                while True:
                    ev.clear()
                    res = await asyncio.to_thread(
                        store.inbox_once, db, address, since, responder=responder, touch_presence=first
                    )
                    first = False
                    remaining = deadline - time.monotonic()
                    if res["messages"] or remaining <= 0:
                        return res
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=min(remaining, 5.0))
                    except asyncio.TimeoutError:
                        pass
            finally:
                _unregister_waiter(db, loop, ev)
        except A2AError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.reason)

    def make(method: str, route: str):
        def endpoint(request: Request, body: dict = Body(default=None)) -> dict:
            try:
                return dispatch(db, method, route, dict(request.query_params), body)
            except A2AError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.reason)
        return endpoint

    app.add_api_route("/v1/a2a/send", send_endpoint, methods=["POST"])
    app.add_api_route("/v1/a2a/inbox", inbox_endpoint, methods=["GET"], dependencies=[Depends(auth)])
    for method, route in HANDLERS:
        if route not in ("/v1/a2a/send", "/v1/a2a/inbox"):
            app.add_api_route(route, make(method, route), methods=[method], dependencies=[Depends(auth)])
