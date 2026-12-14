"""LLM Wiki MCP tools and session-summary wiki logging helpers."""

from __future__ import annotations

import re
from typing import Any, Sequence

from hippocampus import config
from hippocampus.mcp._common import _ensure_bootstrapped
from hippocampus.services import memory as memory_svc
from hippocampus.storage import ledger as ledger_store, transcript as transcript_store


def wiki_init(
    project: str | None = None,
    title: str | None = None,
    workspace_path: str | None = None,
    export_root: str | None = None,
    materialize: bool = False,
) -> dict[str, Any]:
    """Initialize database-backed wiki state for a project."""
    _ensure_bootstrapped()
    from hippocampus.wiki import workspace

    return workspace.init_project(
        project=project,
        title=title,
        workspace_path=workspace_path,
        export_root=export_root,
        materialize=materialize,
    )


def wiki_status(project: str | None = None) -> dict[str, Any]:
    """Return initialization status and page/source/log counts for a wiki project."""
    _ensure_bootstrapped()
    from hippocampus.wiki import projects, storage

    key = projects.derive_project_key(project)
    p = storage.get_project_by_key(key)
    if p is None:
        from hippocampus.wiki.models import blocked_not_initialized

        return blocked_not_initialized(key, workspace_path=projects.current_workspace())
    pages = storage.list_pages(p.id, limit=10_000)
    sources = storage.list_sources(p.id, limit=10_000)
    logs = storage.list_log(p.id, limit=1)
    return {
        "ok": True,
        "blocked": False,
        "project": p.to_dict(),
        "pages": len(pages),
        "sources": len(sources),
        "has_log": bool(logs),
    }


def wiki_lint(project: str | None = None) -> dict[str, Any]:
    """Run wiki consistency and link checks for a project."""
    _ensure_bootstrapped()
    from hippocampus.wiki import lint

    return lint.run(project=project)


def wiki_export(project: str | None = None) -> dict[str, Any]:
    """Materialize wiki SQLite pages into markdown files."""
    _ensure_bootstrapped()
    from hippocampus.wiki import export, projects

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None
    return export.materialize(p)


def wiki_ingest(
    raw_path: str,
    project: str | None = None,
    dry_run: bool = False,
    materialize: bool = False,
) -> dict[str, Any]:
    """Ingest a raw source file or directory into the project wiki."""
    _ensure_bootstrapped()
    from hippocampus.wiki import ingest

    return ingest.ingest(raw_path, project=project, dry_run=dry_run, materialize=materialize)


def wiki_query(question: str, project: str | None = None, limit: int | None = None) -> dict[str, Any]:
    """Search wiki pages and sources for a question."""
    _ensure_bootstrapped()
    from hippocampus.wiki import query as wiki_query_mod

    return wiki_query_mod.query(
        question,
        project=project,
        limit=int(limit if limit is not None else config.get_setting("wiki_query_limit") or 8),
    )


def wiki_file_answer(
    title: str,
    markdown: str,
    project: str | None = None,
    materialize: bool = False,
    source_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Persist a synthesized answer page into the project wiki."""
    _ensure_bootstrapped()
    from hippocampus.wiki import query as wiki_query_mod

    return wiki_query_mod.file_answer(
        title,
        markdown,
        project=project,
        materialize=materialize,
        source_ids=list(source_ids or []),
    )


def wiki_index(project: str | None = None) -> dict[str, Any]:
    """Refresh and return the project's wiki index page."""
    _ensure_bootstrapped()
    from hippocampus.wiki import index as wiki_index_mod, projects

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None
    page = wiki_index_mod.refresh(p)
    return {"ok": True, "project": p.to_dict(), "page": page.to_dict(), "markdown": page.markdown}


def wiki_log(project: str | None = None, limit: int = 20) -> dict[str, Any]:
    """Refresh and return the project's wiki log page and recent entries."""
    _ensure_bootstrapped()
    from hippocampus.wiki import log as wiki_log_mod, projects, storage

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None
    page = wiki_log_mod.refresh(p)
    return {
        "ok": True,
        "project": p.to_dict(),
        "entries": [e.to_dict() for e in storage.list_log(p.id, limit=limit)],
        "page": page.to_dict(),
        "markdown": page.markdown,
    }


def wiki_get_page(page: str, project: str | None = None) -> dict[str, Any]:
    """Resolve and return a single wiki page by ID, path, or title."""
    _ensure_bootstrapped()
    from hippocampus.wiki import projects, storage

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None

    pg = storage.resolve_page(p.id, page)
    if pg is None:
        return {
            "ok": False,
            "found": False,
            "reason": "page_not_found",
            "page_ref": page,
            "project": p.to_dict(),
        }
    source_records = [s.to_dict() for s in storage.sources_by_ids(p.id, pg.sources)]
    return {
        "ok": True,
        "found": True,
        "project": p.to_dict(),
        "page": pg.to_dict(),
        "markdown": pg.markdown,
        "source_records": source_records,
    }


def wiki_update_page(
    page: str,
    markdown: str,
    title: str | None = None,
    status: str | None = None,
    project: str | None = None,
    materialize: bool = False,
) -> dict[str, Any]:
    """Update an existing wiki page's markdown, title, or status."""
    _ensure_bootstrapped()
    from hippocampus.wiki import export, index as wiki_index_mod, log as wiki_log_mod, projects, storage

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None

    existing = storage.resolve_page(p.id, page)
    if existing is None:
        return {
            "ok": False,
            "found": False,
            "reason": "page_not_found",
            "page_ref": page,
            "project": p.to_dict(),
        }

    updated = storage.update_page(
        p.id,
        existing.id,
        markdown=markdown,
        title=title,
        status=status,
    )
    if updated is None:
        return {
            "ok": False,
            "found": False,
            "reason": "page_not_found",
            "page_ref": page,
            "project": p.to_dict(),
        }

    storage.append_log(
        p.id,
        kind="update",
        title=updated.title,
        details=f"Updated `{updated.path}`.",
        page_id=updated.id,
    )
    pages_updated: list[dict[str, Any]] = []
    if updated.page_type != "index":
        pages_updated.append(wiki_index_mod.refresh(p).to_dict())
    if updated.page_type != "log":
        pages_updated.append(wiki_log_mod.refresh(p).to_dict())
    written_paths: list[str] = []
    if materialize:
        written_paths = export.materialize(p).get("written_paths", [])
    return {
        "ok": True,
        "found": True,
        "project": p.to_dict(),
        "page": updated.to_dict(),
        "pages_updated": pages_updated,
        "materialized": materialize,
        "written_paths": written_paths,
    }


def wiki_delete_page(page: str, project: str | None = None) -> dict[str, Any]:
    """Delete a wiki page by ID, path, or title and refresh index/log."""
    _ensure_bootstrapped()
    from hippocampus.wiki import index as wiki_index_mod, log as wiki_log_mod, projects, storage

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None

    deleted = storage.delete_page(p.id, page)
    if deleted is None:
        return {
            "ok": False,
            "found": False,
            "deleted": False,
            "reason": "page_not_found",
            "page_ref": page,
            "project": p.to_dict(),
        }

    storage.append_log(
        p.id,
        kind="delete",
        title=deleted.title,
        details=f"Deleted `{deleted.path}` ({deleted.id}).",
    )
    pages_updated: list[dict[str, Any]] = [
        wiki_index_mod.refresh(p).to_dict(),
        wiki_log_mod.refresh(p).to_dict(),
    ]
    return {
        "ok": True,
        "found": True,
        "deleted": True,
        "project": p.to_dict(),
        "page": deleted.to_dict(),
        "pages_updated": pages_updated,
    }


def _append_session_summary_to_wiki(
    session_id: str,
    client_name: str,
    entries: list[ledger_store.LedgerEntry],
    explicit_summary: str | None,
) -> dict[str, Any]:
    from hippocampus.wiki import export, log as wiki_log_mod, projects, storage, workspace

    project_key = projects.derive_project_key()
    project = storage.get_project_by_key(project_key)
    initialized = project is None
    if initialized:
        workspace.init_project(
            project=project_key,
            workspace_path=projects.current_workspace(),
            materialize=False,
        )
        project = storage.get_project_by_key(project_key)
    if project is None:
        return {"ok": False, "reason": "wiki_init_failed", "project_key": project_key}

    resolved_summary = (explicit_summary or memory_svc.derive_summary(entries)).strip() or "Session summary"
    transcript_entries = transcript_store.current_entries(session_id, limit=500)
    lessons = _extract_lessons(entries, transcript_entries)
    details = _render_session_log_details(
        session_id=session_id,
        client_name=client_name,
        summary=resolved_summary,
        entries=entries,
        lessons=lessons,
    )
    entry = storage.append_log(
        project.id,
        kind="session-summary",
        title=resolved_summary,
        details=details,
        metadata={
            "session_id": session_id,
            "client": client_name,
            "lessons": lessons,
        },
    )
    page = wiki_log_mod.refresh(project)
    written_paths: list[str] = []
    if bool(config.get_setting("wiki_materialize_default")):
        written_paths = export.materialize(project).get("written_paths", [])
    return {
        "ok": True,
        "initialized": initialized,
        "project": project.to_dict(),
        "entry": entry.to_dict(),
        "page": page.to_dict(),
        "lessons": lessons,
        "written_paths": written_paths,
    }


def _extract_lessons(entries: list[ledger_store.LedgerEntry], transcript_entries: Sequence[Any]) -> list[str]:
    lessons: list[str] = []
    for e in entries:
        if e.kind in {"decision", "blocker"}:
            lessons.append(f"{e.kind}: {e.content}")
        elif e.kind == "note" or _looks_like_lesson(e.content):
            lessons.append(e.content)
    for e in transcript_entries:
        if e.role in {"assistant_summary", "reasoning_summary", "user"} and _looks_like_lesson(e.content):
            lessons.append(_first_line(e.content))
    return _unique(lessons)[:12]


def _looks_like_lesson(text: str) -> bool:
    return bool(re.search(r"\b(learned|lesson|remember|prefer|avoid|always|never|must|should)\b", text, re.I))


def _first_line(text: str, limit: int = 180) -> str:
    line = next(iter((text or "").strip().splitlines()), "").strip()
    return line[:limit].rstrip()


def _unique(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        key = cleaned.casefold()
        if not cleaned or key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return out


def _render_session_log_details(
    *,
    session_id: str,
    client_name: str,
    summary: str,
    entries: list[ledger_store.LedgerEntry],
    lessons: list[str],
) -> str:
    lines = [
        f"Session: `{session_id}`",
        f"Client: `{client_name}`",
        "",
        "### Summary",
        "",
        summary,
        "",
    ]
    if lessons:
        lines.extend(["### Lessons Learned", ""])
        lines.extend(f"- {lesson}" for lesson in lessons)
        lines.append("")
    lines.extend(["### Ledger", "", memory_svc.render_ledger_as_fragment(entries, explicit_summary=None)])
    return "\n".join(lines).strip()
