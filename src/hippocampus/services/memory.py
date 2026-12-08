"""Core non-MCP domain helpers for long-term memory and ledger distillation."""

from __future__ import annotations

import os
import re
from typing import Any, Sequence

from hippocampus import config
from hippocampus.storage import (
    feedback,
    fragments as frag_store,
    ledger as ledger_store,
    sessions,
)
from hippocampus.sync import obsidian_mirror

# ULID alphabet: Crockford base32 — no I, L, O, U.
FRAGMENT_ID_RE = re.compile(r"frag_[0-9A-HJKMNP-TV-Z]{26}")
NEIGHBOR_CONTENT_CHARS = 400
DISTILL_SECTIONS: tuple[tuple[str, int | None], ...] = (
    ("goal", 1),
    ("decision", None),
    ("blocker", None),
    ("done", 5),
    ("next", 3),
)


def ensure_bootstrapped() -> None:
    """Idempotent initialisation: dirs, DB, mirror hooks."""
    config.ensure_dirs()
    from hippocampus.storage import db as sdb

    sdb.init_db()
    obsidian_mirror.bootstrap_hooks()


def client_from_env() -> str:
    """Identify the calling AI client via env var (MCP clients set HIPPOCAMPUS_CLIENT)."""
    return os.environ.get("HIPPOCAMPUS_CLIENT", "unknown").strip().lower() or "unknown"


def client_name(client: str | None = None) -> str:
    """Normalize explicit or environment client name, falling back to 'cli'."""
    name = (client or client_from_env()).strip().lower()
    if not name or name == "unknown":
        return "cli"
    return name


def as_dict(frag: frag_store.Fragment) -> dict[str, Any]:
    """Serialize a Fragment dataclass to a dict."""
    return frag.to_dict()


def current_project(client: str | None = None) -> str | None:
    """Return the active project for the calling client, or None."""
    try:
        return sessions.current_project(client_name(client))
    except Exception:
        return None


def active_session_id(client: str | None = None) -> str | None:
    """Return the open session id for the calling client if one exists."""
    try:
        return sessions.current_session_id(
            client_name(client), session_key=sessions.derive_session_key(), open_if_missing=False
        )
    except Exception:
        return None


def check_supersedable(old_id: str, project: str | None) -> None:
    """Validate that `old_id` exists, is not already superseded, and matches `project`."""
    old = frag_store.get(old_id)
    if old is None:
        raise ValueError(f"fragment to supersede not found: {old_id}")
    if old.superseded_by:
        raise ValueError(f"{old_id} is already superseded by {old.superseded_by}")
    if old.project != project:
        raise ValueError(
            f"{old_id} belongs to project {old.project or '(global)'}, not {project or '(global)'}"
        )


def link_supersede(old_id: str, new_id: str) -> frag_store.Fragment:
    """Mark `old_id` as superseded by `new_id` and record feedback."""
    updated = frag_store.update_fields(old_id, superseded_by=new_id)
    feedback.log(old_id, "supersede", reason=new_id)
    return updated


def similar_fragments(
    frag: frag_store.Fragment,
    limit: int = 3,
    *,
    threshold: float | None = None,
    allowed_ids: set[str] | None = None,
    detail: bool = False,
) -> list[dict[str, Any]] | None:
    """Live same-project fragments close to `frag`; None when embeddings are unavailable.

    `allowed_ids` replaces the project scope as the candidate pool; `detail`
    adds content, review_state and source_type to each hit.
    """
    try:
        from hippocampus.embeddings import load_provider, search as semantic_search

        if load_provider() is None:
            return None
        if threshold is None:
            raw_threshold = config.get_setting("remember_similar_threshold")
            threshold = 0.85 if raw_threshold is None else float(raw_threshold)
        pool = frag_store.ids_in_scope(frag.project, "project") if allowed_ids is None else allowed_ids
        allowed = set(pool or ())
        allowed.discard(frag.id)
        if not allowed:
            return []
        hits = semantic_search.semantic_topk(
            semantic_search._text_for_fragment(frag), k=limit * 3, allowed_ids=allowed
        )
    except Exception:
        return None
    similar: list[dict[str, Any]] = []
    for fid, score in hits:
        if score < threshold or len(similar) >= limit:
            break
        other = frag_store.get(fid)
        if other is None or other.project != frag.project or other.superseded_by:
            continue
        item: dict[str, Any] = {"id": other.id, "summary": other.summary}
        if detail:
            item.update(
                content=other.content[:NEIGHBOR_CONTENT_CHARS],
                review_state=other.review_state,
                source_type=other.source_type,
            )
        item["score"] = round(float(score), 4)
        similar.append(item)
    return similar


def remember(
    content: str,
    summary: str | None = None,
    tags: Sequence[str] | None = None,
    source_type: str = "manual",
    source_ref: str | None = None,
    pinned: bool = False,
    project: str | None = None,
    scope: str = "project",
    supersedes: str | None = None,
) -> dict[str, Any]:
    """Store a fragment. It belongs to `project` (default: the current
    session's project). `scope='global'` stores it without a project so it
    is visible everywhere (V11). `supersedes` names a fragment this one
    corrects; it stops being recalled or injected.

    Without `supersedes`, the result lists near-duplicates in the same
    project as `similar` so the caller can supersede instead."""
    ensure_bootstrapped()

    content = (content or "").strip()
    if not content:
        raise ValueError("content is required")
    if scope == "global":
        project = None
    elif project is None:
        project = current_project()
    if supersedes:
        check_supersedable(supersedes, project)
    if source_ref is None and scope != "global":
        source_ref = active_session_id()

    resolved_summary = (summary or "").strip()
    if not resolved_summary:
        snippet = content.split("\n", 1)[0][:160]
        for sep in (". ", "? ", "! "):
            if sep in snippet:
                resolved_summary = snippet.split(sep, 1)[0].strip() + sep.strip()
                break
        if not resolved_summary:
            resolved_summary = snippet

    frag = frag_store.create(
        content=content,
        summary=resolved_summary,
        tags=list(tags or []),
        source_type=source_type,
        source_ref=source_ref,
        pinned=pinned,
        project=project,
    )
    if frag is None:
        return {"stored": False, "reason": "rejected_before"}
    # Try to embed synchronously; failure is non-fatal (fragment already
    # stored, can be re-embedded later via `hippo reindex`).
    try:
        from hippocampus.embeddings import search as semantic_search

        semantic_search.upsert_for_fragment(frag.id)
    except Exception:
        pass
    out: dict[str, Any] = {"stored": True, "fragment": as_dict(frag)}
    if supersedes:
        out["superseded"] = as_dict(link_supersede(supersedes, frag.id))
    else:
        similar = similar_fragments(frag)
        if similar is not None:
            out["similar"] = similar
            if similar:
                best = similar[0]["id"]
                out["hint"] = f'Near-duplicate exists; if this replaces it, use supersedes="{best}".'
    return out


def is_markup(text: str) -> bool:
    """Return True if text appears to contain XML/HTML hook markup."""
    return "<" in (text or "")


def derive_summary(entries: list[ledger_store.LedgerEntry]) -> str:
    """Derive a concise session summary string from ledger entries."""
    goal = next((e for e in entries if e.kind == "goal" and not is_markup(e.content)), None)
    if goal:
        return f"Session summary: {goal.content[:120]}"
    first_ask = next((e for e in entries if e.kind == "ask" and not is_markup(e.content)), None)
    if first_ask:
        return f"Session summary: {first_ask.content[:120]}"
    return "Session summary"


def render_ledger_as_fragment(
    entries: list[ledger_store.LedgerEntry], *, explicit_summary: str | None
) -> str:
    """Distil a ledger into a bounded fragment: goal, decisions, blockers,
    the last dones and nexts. Asks and any markup lines are dropped (V11)."""
    max_chars = int(config.get_setting("distill_max_chars") or 0)
    lines: list[str] = []
    if explicit_summary and not is_markup(explicit_summary):
        lines.append(explicit_summary.strip())
        lines.append("")
    by_kind: dict[str, list[str]] = {}
    for e in entries:
        if is_markup(e.content):
            continue
        by_kind.setdefault(e.kind, []).append(f"- {' '.join(e.content.split())}")
    for kind, keep_last in DISTILL_SECTIONS:
        items = by_kind.get(kind, [])
        if not items:
            continue
        if keep_last is not None:
            items = items[-keep_last:]
        lines.append(f"**{kind.title()}**")
        lines.extend(items)
        lines.append("")
    text = "\n".join(lines).strip()
    if max_chars and len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def auto_end_idle_sessions() -> dict[str, Any]:
    """Close idle sessions and optionally distill them (delegates to working service)."""
    from hippocampus.services.working import auto_end_idle_sessions as _impl

    return _impl()
