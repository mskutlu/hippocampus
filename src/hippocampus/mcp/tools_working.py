"""Working-memory MCP tools (ledger progress, handoff, transcripts, session rotation)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from hippocampus import config
from hippocampus.dynamics import boost as boost_dyn, outcomes as outcomes_dyn
from hippocampus.mcp._common import (
    FRAGMENT_ID_RE,
    _as_dict,
    _client_name,
    _ensure_bootstrapped,
)
from hippocampus.services import memory as memory_svc, working as working_svc
from hippocampus.storage import (
    fragments as frag_store,
    ledger as ledger_store,
    sessions,
    transcript as transcript_store,
)

_refresh_working_block = working_svc.refresh_working_block
_session_row = working_svc.session_row
_write_session_handoff = working_svc.write_session_handoff
_settle_outcomes = working_svc.settle_outcomes
auto_end_idle_sessions = working_svc.auto_end_idle_sessions

_is_markup = memory_svc.is_markup
_derive_summary = memory_svc.derive_summary
_DISTILL_SECTIONS = memory_svc.DISTILL_SECTIONS
_render_ledger_as_fragment = memory_svc.render_ledger_as_fragment


def _current_context(client_name: str) -> tuple[str, str]:
    session_key = sessions.derive_session_key()
    session_id = sessions.current_session_id(client_name, session_key=session_key, open_if_missing=True)
    return session_id, session_key


def _log_progress_transcript(
    *,
    session_id: str,
    session_key: str,
    client_name: str,
    kind: str,
    content: str,
    details: str | None,
) -> None:
    if not bool(config.get_setting("transcript_capture_enabled")):
        return
    if kind == "ask" and os.environ.get("HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED"):
        return
    role = "user" if kind == "ask" else ("reasoning_summary" if kind == "decision" else "assistant_summary")
    full_content = content if not details else f"{content}\n\n{details}"
    try:
        transcript_store.log_entry(
            session_id=session_id,
            client=client_name,
            session_key=session_key,
            role=role,
            content=full_content,
            source_event=f"log_progress:{kind}",
            metadata={"ledger_kind": kind},
        )
    except Exception:
        pass


def log_progress(
    kind: str,
    content: str,
    details: str | None = None,
    client: str | None = None,
) -> dict[str, Any]:
    """Append a working-memory entry and refresh the WORKING block.

    Side-effect: any `frag_...` id mentioned in `content` or `details` is
    boosted as if recalled, with context_tag=`log_progress:<kind>` so the
    AI's activity implicitly strengthens the fragments it's working with.
    """
    _ensure_bootstrapped()

    client_name = _client_name(client)
    session_id, session_key = _current_context(client_name)

    entry = ledger_store.log_entry(
        session_id=session_id,
        client=client_name,
        kind=kind,
        content=content,
        details=details,
    )
    if entry is None:
        return {
            "logged": False,
            "reason": "duplicate_within_dedup_window",
            "session_id": session_id,
        }

    _log_progress_transcript(
        session_id=session_id,
        session_key=session_key,
        client_name=client_name,
        kind=kind,
        content=content,
        details=details,
    )

    # v1.6.0 — negation inference (B4). When the user pushes back at the start
    # of an ask, demote the most recent fragment we boosted in this session.
    demoted_id: str | None = None
    if kind == "ask" and content:
        try:
            from hippocampus.dynamics import negation as negation_dyn

            demoted_id = negation_dyn.infer_and_forget(content, session_id=session_id)
        except Exception:
            demoted_id = None
        if demoted_id is None and outcomes_dyn.recording_active():
            try:
                outcomes_dyn.on_ask(session_id, content, entry.id)
            except Exception:
                pass

    # Auto-tag / boost fragments referenced in the entry by explicit `frag_…` id.
    referenced_ids: list[str] = []
    haystack = " ".join(filter(None, [content, details]))
    for match in FRAGMENT_ID_RE.findall(haystack):
        frag = frag_store.get(match)
        if frag is None:
            continue
        boost_dyn.boost(
            match,
            context_tag=f"log_progress:{kind}",
            session_id=session_id,
            client=client_name,
        )
        referenced_ids.append(match)
    if kind == "done" and referenced_ids and outcomes_dyn.recording_active():
        try:
            outcomes_dyn.on_done_cites(session_id, referenced_ids)
        except Exception:
            pass

    # v1.6.0 — also boost the top-K semantically-matched fragments (A5 + C2).
    # Means every log_progress reinforces the knowledge graph, not just entries
    # the AI bothered to cite by id. Cluster propagation pushes a smaller boost
    # to first-degree neighbors so co-accessed knowledge stays warm.
    auto_boosted: list[str] = []
    try:
        k = int(config.get_setting("log_progress_recall_boost_k") or 0)
        min_score = float(config.get_setting("log_progress_recall_min_score") or 0.0)
        if k > 0 and haystack.strip():
            from hippocampus.embeddings import search as semantic_search

            hits = semantic_search.semantic_topk(
                haystack,
                k=max(k * 4, k),
                allowed_ids=frag_store.ids_in_scope(sessions.session_project(session_id), "project"),
            )
            keepers: list[str] = []
            for fragment_id, score in hits:
                sem = float(score)
                if sem < min_score:
                    continue
                if fragment_id in referenced_ids or frag_store.get(fragment_id) is None:
                    continue
                keepers.append(fragment_id)
                if len(keepers) >= k:
                    break
            if keepers:
                boost_dyn.boost_many(
                    keepers,
                    context_tag=f"log_progress_auto:{kind}",
                    session_id=session_id,
                    client=client_name,
                    cluster_propagate=True,
                    via="auto" if outcomes_dyn.evidence_mode() else "recall",
                )
                auto_boosted = keepers
    except Exception:
        # Best-effort enrichment; never break log_progress.
        auto_boosted = []

    # Handoff first so the fresh working block can advertise its path.
    handoff_path, goal = _write_session_handoff(session_id, client_name)
    _refresh_working_block(client_name)
    # `goal` is echoed on every call so the authoritative goal re-enters the
    # model's context via the tool-result channel — compaction-proof even for
    # clients with no lifecycle hooks.
    return {
        "logged": True,
        "entry": entry.to_dict(),
        "goal": goal,
        "handoff_path": handoff_path,
        "boosted_fragments": referenced_ids,
        "auto_boosted_fragments": auto_boosted,
        "demoted_fragment_id": demoted_id,
    }


def auto_remember(prompt: str, client: str | None = None) -> dict[str, Any]:
    """V9 G5 — scan a user prompt for autoremember triggers and persist if found.

    Returns {"remembered": bool, "fragment": <dict|None>, "trigger": <str|None>}.
    Designed to be called by the UserPromptSubmit hook on every turn.
    """
    _ensure_bootstrapped()
    client_name = _client_name(client)

    from hippocampus.dynamics import autoremember as auto_dyn

    rule = auto_dyn.detect(prompt or "")
    if rule is None:
        return {"remembered": False, "fragment": None, "trigger": None}

    frag = auto_dyn.auto_remember_from_prompt(prompt, client=client_name)
    if frag is None:
        return {"remembered": False, "fragment": None, "trigger": rule.trigger, "reason": "duplicate_or_disabled"}
    return {"remembered": True, "fragment": frag, "trigger": rule.trigger}


def undo_last_entry(client: str | None = None) -> dict[str, Any]:
    """Pop the most recent ledger entry for the client's current session.

    Refuses if the entry is older than 5 minutes — use `end_progress` for
    older corrections.
    """
    _ensure_bootstrapped()
    client_name = _client_name(client)
    try:
        sid = sessions.current_session_id(client_name, open_if_missing=False)
    except RuntimeError:
        return {"undone": False, "reason": "no_active_session", "client": client_name}

    peek = ledger_store.current_entries(sid)
    if not peek:
        return {"undone": False, "reason": "empty_ledger", "session_id": sid}

    last = peek[-1]
    try:
        created_at = datetime.fromisoformat(last.created_at.replace("Z", "+00:00"))
    except ValueError:
        created_at = datetime.now(timezone.utc)
    age = datetime.now(timezone.utc) - created_at
    if age > timedelta(minutes=5):
        return {
            "undone": False,
            "reason": "entry_too_old",
            "age_seconds": age.total_seconds(),
            "last_entry": last.to_dict(),
        }

    deleted = ledger_store.delete_last_entry(sid)
    _refresh_working_block(client_name)
    _write_session_handoff(sid, client_name)
    return {"undone": True, "entry": deleted.to_dict() if deleted else None}


def get_progress(client: str | None = None, full: bool = False) -> dict[str, Any]:
    """Return the current session's working-memory ledger and active goal."""
    _ensure_bootstrapped()
    client_name = _client_name(client)
    try:
        sid = sessions.current_session_id(client_name, open_if_missing=False)
    except RuntimeError:
        return {"client": client_name, "session_id": None, "goal": None, "entries": []}

    entries = ledger_store.current_entries(sid)
    from hippocampus import handoff as handoff_mod

    goal_entry = handoff_mod.current_goal(entries)
    handoff_file = handoff_mod.handoff_path(sid)
    payload = [e.to_dict() for e in entries]
    if not full:
        payload = payload[-50:]  # last 50 is usually plenty
    return {
        "client": client_name,
        "session_id": sid,
        "goal": goal_entry.content if goal_entry else None,
        "handoff_path": str(handoff_file) if handoff_file.exists() else None,
        "count": len(entries),
        "entries": payload,
    }


def get_handoff(client: str | None = None) -> dict[str, Any]:
    """Return the handoff document for the current session.

    When no session is active for this client+session_key, falls back to the
    most recent session's handoff — that is the resume path: a fresh session
    (e.g. after a crash, restart, or compaction gone wrong) can call this to
    recover the goal and the full task state.
    """
    _ensure_bootstrapped()
    from hippocampus import handoff as handoff_mod

    client_name = _client_name(client)
    session_key = sessions.derive_session_key()
    resumed = False
    try:
        sid = sessions.current_session_id(client_name, session_key=session_key, open_if_missing=False)
    except RuntimeError:
        sid = None

    entries = ledger_store.current_entries(sid) if sid else []
    # A fresh/empty session (e.g. right after end_progress rotated, or after a
    # restart) has nothing to hand off — fall back to the most recent prior
    # session for this client+workspace. That is the resume path.
    if not entries and (sid is None or not handoff_mod.handoff_path(sid).exists()):
        from hippocampus.storage.db import get_ro_conn

        with get_ro_conn() as conn:
            row = conn.execute(
                """
                SELECT id FROM sessions
                WHERE client = ? AND session_key = ? AND id IS NOT ?
                ORDER BY started_at DESC LIMIT 1
                """,
                (client_name, session_key, sid),
            ).fetchone()
        if row:
            sid = row["id"]
            entries = ledger_store.current_entries(sid)
            resumed = True

    if sid is None:
        return {"client": client_name, "session_id": None, "exists": False, "content": None}
    goal_entry = handoff_mod.current_goal(entries)
    path = handoff_mod.handoff_path(sid)
    if not path.exists() and entries:
        # Sessions predating the handoff feature: materialize on demand.
        path_str, _ = _write_session_handoff(sid, client_name, entries)
        path = Path(path_str) if path_str else path

    return {
        "client": client_name,
        "session_id": sid,
        "resumed_from_previous_session": resumed,
        "goal": goal_entry.content if goal_entry else None,
        "path": str(path),
        "exists": path.exists(),
        "content": path.read_text(encoding="utf-8") if path.exists() else None,
    }


def log_transcript(
    role: str,
    content: str,
    source_event: str | None = None,
    metadata: dict[str, Any] | None = None,
    client: str | None = None,
) -> dict[str, Any]:
    """Store raw/visible transcript content for the current session.

    This is for raw user prompts, visible assistant responses, tool/system
    snippets, and explicit reasoning summaries. Hidden chain-of-thought should
    never be stored; use role='reasoning_summary' for a concise visible
    reasoning summary instead.
    """
    _ensure_bootstrapped()
    if not bool(config.get_setting("transcript_capture_enabled")):
        return {"logged": False, "reason": "transcript_capture_disabled"}
    client_name = _client_name(client)
    session_id, session_key = _current_context(client_name)
    entry = transcript_store.log_entry(
        session_id=session_id,
        client=client_name,
        session_key=session_key,
        role=role,
        content=content,
        source_event=source_event,
        metadata=metadata,
    )
    if entry is None:
        return {
            "logged": False,
            "reason": "duplicate_within_dedup_window",
            "session_id": session_id,
            "session_key": session_key,
        }
    return {"logged": True, "entry": entry.to_dict()}


def get_transcript(client: str | None = None, limit: int = 200) -> dict[str, Any]:
    """Return captured transcript rows for the client's active session."""
    _ensure_bootstrapped()
    client_name = _client_name(client)
    session_key = sessions.derive_session_key()
    try:
        sid = sessions.current_session_id(client_name, session_key=session_key, open_if_missing=False)
    except RuntimeError:
        return {"client": client_name, "session_key": session_key, "session_id": None, "entries": []}
    entries = transcript_store.current_entries(sid, limit=limit)
    return {
        "client": client_name,
        "session_key": session_key,
        "session_id": sid,
        "count": len(entries),
        "entries": [e.to_dict() for e in entries],
    }


def end_progress(
    distill_to_fragment: bool = False,
    summary: str | None = None,
    tags: Sequence[str] | None = None,
    client: str | None = None,
) -> dict[str, Any]:
    """Close the current session for `client` and optionally distill a fragment."""
    _ensure_bootstrapped()
    client_name = _client_name(client)

    try:
        sid = sessions.current_session_id(client_name, open_if_missing=False)
    except RuntimeError:
        return {"rotated": False, "reason": "no_active_session", "client": client_name}

    entries = ledger_store.current_entries(sid)
    wiki_log_result = None
    if entries:
        from hippocampus.wiki import projects as wiki_projects, storage as wiki_storage

        if bool(config.get_setting("wiki_enabled")) or (
            wiki_storage.get_project_by_key(wiki_projects.derive_project_key()) is not None
        ):
            from hippocampus.mcp.tools_wiki import _append_session_summary_to_wiki

            wiki_log_result = _append_session_summary_to_wiki(sid, client_name, entries, summary)
    stored_fragment: dict | None = None
    if distill_to_fragment:
        if not entries:
            return {"rotated": False, "reason": "no_entries_to_distill", "session_id": sid}
        content = _render_ledger_as_fragment(entries, explicit_summary=summary)
        resolved_summary = (summary or _derive_summary(entries)).strip() or "session summary"
        frag = frag_store.create(
            content=content,
            summary=resolved_summary,
            tags=list(tags or []) + ["session-summary", client_name],
            source_type="session-summary",
            source_ref=sid,
            project=sessions.session_project(sid),
        )
        stored_fragment = _as_dict(frag) if frag else None

    handoff_path, _ = _write_session_handoff(
        sid, client_name, entries, status="completed", final_summary=summary
    )

    _settle_outcomes(sid)
    new_sid = sessions.rotate(client_name)
    _refresh_working_block(client_name)

    return {
        "rotated": True,
        "previous_session_id": sid,
        "new_session_id": new_sid,
        "client": client_name,
        "distilled_fragment": stored_fragment,
        "handoff_path": handoff_path,
        "wiki_log": wiki_log_result,
    }
