"""Core non-MCP domain helpers for working-memory sessions and handoffs."""

from __future__ import annotations

from typing import Any

from hippocampus import config
from hippocampus.clients.injector import (
    format_working_block,
    remove_working_block,
    upsert_working_block,
)
from hippocampus.clients.registry import by_name
from hippocampus.dynamics import outcomes as outcomes_dyn
from hippocampus.services.memory import (
    derive_summary,
    ensure_bootstrapped,
    render_ledger_as_fragment,
)
from hippocampus.storage import (
    fragments as frag_store,
    ledger as ledger_store,
    sessions,
)


def session_row(session_id: str) -> dict | None:
    """Fetch a single session row as a dict, or None if missing."""
    from hippocampus.storage.db import get_ro_conn

    with get_ro_conn() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def refresh_working_block(client: str, session_key: str | None = None) -> None:
    """Regenerate the WORKING block for one client's rules file.

    Called after every `log_progress` so the block reflects the new state on
    the very next AI turn. Idempotent (hash-checked) so a no-op logs nothing
    to disk.
    """
    spec = by_name(client)
    if spec is None:
        return
    if not spec.rules_working_block:
        remove_working_block(spec.rules_path)
        return
    try:
        sid = sessions.current_session_id(client, session_key=session_key, open_if_missing=False)
        entries = ledger_store.current_entries(sid)
        row = session_row(sid)
        started_at = row["started_at"] if row else None
    except (RuntimeError, Exception):
        sid = None
        entries = []
        started_at = None

    handoff_path: str | None = None
    if sid is not None:
        from hippocampus import handoff as handoff_mod

        candidate = handoff_mod.handoff_path(sid)
        if candidate.exists():
            handoff_path = str(candidate)

    block = format_working_block(
        session_id=sid,
        client=client,
        started_at=started_at,
        entries=entries,
        handoff_path=handoff_path,
    )
    upsert_working_block(
        spec.rules_path,
        block,
        create_if_missing=True,
        header_when_creating=spec.creation_header,
    )


def write_session_handoff(
    session_id: str,
    client: str,
    entries: list | None = None,
    *,
    status: str = "active",
    final_summary: str | None = None,
) -> tuple[str | None, str | None]:
    """Write the session's handoff file (best-effort).

    Returns (handoff_path, current_goal_content); (None, goal) when the
    feature is disabled or the write fails.
    """
    from hippocampus import handoff as handoff_mod

    if entries is None:
        try:
            entries = ledger_store.current_entries(session_id)
        except Exception:
            entries = []
    goal_entry = handoff_mod.current_goal(entries)
    goal = goal_entry.content if goal_entry else None
    if not handoff_mod.enabled():
        return None, goal
    try:
        row = session_row(session_id) or {}
        path, _ = handoff_mod.write_handoff(
            session_id=session_id,
            client=client,
            entries=entries,
            session_key=row.get("session_key"),
            started_at=row.get("started_at"),
            status=status,
            final_summary=final_summary,
        )
        return str(path), goal
    except Exception:
        return None, goal


def settle_outcomes(session_id: str) -> None:
    """Best-effort outcome settlement for a closing session."""
    try:
        outcomes_dyn.settle_session(session_id)
    except Exception:
        pass


def auto_end_idle_sessions() -> dict[str, Any]:
    """Close any open session whose last activity exceeds `auto_end_idle_minutes`.

    v1.6.0: also auto-distills any closed session that has at least
    `auto_distill_min_entries` ledger entries into a `source_type=session-summary`
    fragment. This turns the 12.9% distillation rate measured pre-1.6 into
    something close to "every meaningful session leaves a durable trace".

    Called from the decay cycle, so it runs at most once per hour.
    """
    ensure_bootstrapped()
    minutes = config.get_setting("auto_end_idle_minutes")
    if not minutes:  # None or 0 disables
        return {"ended": 0, "reason": "disabled"}
    minutes_int = int(minutes)
    min_entries = int(config.get_setting("auto_distill_min_entries") or 0)

    ended: list[dict[str, Any]] = []
    for sid, client, session_key in sessions.idle_sessions(minutes_int):
        distilled_id: str | None = None
        try:
            entries = ledger_store.current_entries(sid)
        except Exception:
            entries = []
        if min_entries > 0 and len(entries) >= min_entries:
            try:
                summary = derive_summary(entries)
                content = render_ledger_as_fragment(entries, explicit_summary=summary)
                frag = frag_store.create(
                    content=content,
                    summary=summary,
                    tags=["session-summary", client, "auto-distilled"],
                    source_type="session-summary",
                    source_ref=sid,
                    project=sessions.session_project(sid),
                )
                if frag is not None:
                    distilled_id = frag.id
                    try:
                        from hippocampus.embeddings import search as semantic_search

                        semantic_search.upsert_for_fragment(frag.id)
                    except Exception:
                        pass
            except Exception:
                distilled_id = None

        write_session_handoff(sid, client, entries, status="auto-closed")
        settle_outcomes(sid)
        sessions.close_session(sid)
        refresh_working_block(client, session_key=session_key)
        ended.append({
            "session_id": sid,
            "client": client,
            "session_key": session_key,
            "entries": len(entries),
            "distilled_fragment_id": distilled_id,
        })
    return {"ended": len(ended), "minutes": minutes_int, "sessions": ended}
