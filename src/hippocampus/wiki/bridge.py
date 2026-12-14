"""Bridge helpers synchronizing curated wiki pages and memory fragments."""

from __future__ import annotations

from typing import Any

from hippocampus.storage import fragments as frag_store
from hippocampus.storage.db import get_ro_conn
from hippocampus.wiki import index as wiki_index
from hippocampus.wiki import log as wiki_log
from hippocampus.wiki import projects, storage
from hippocampus.wiki.models import WikiPage, WikiProject

CURATED_PAGE_TYPES = ("analysis", "entity", "concept", "topic")
_AUTO_LIST_NORMALIZED = frozenset({"topic:ingested-sources", "topic:project-fragments"})
_PROJECT_FRAGMENTS_PATH = "wiki/topics/Project-Fragments.md"


def _page_summary(page: WikiPage) -> str:
    raw = str(page.frontmatter.get("summary") or "").strip()
    if raw:
        return raw[:160]
    lines = [
        ln.strip()
        for ln in (page.markdown or "").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    body = " ".join(lines) if lines else page.title
    text = f"{page.title} — {body}" if body != page.title else page.title
    return text[:157].rstrip() + "..." if len(text) > 160 else text


def _maybe_embed_fragment(fragment_id: str) -> None:
    try:
        from hippocampus.embeddings import search as semantic_search

        semantic_search.upsert_for_fragment(fragment_id)
    except Exception:
        pass


def _sync_wiki_to_fragments(p: WikiProject, *, dry_run: bool) -> dict[str, Any]:
    created = 0
    updated = 0
    unchanged = 0
    fragment_project = p.project_key

    pages = [
        pg
        for pg in storage.list_pages(p.id, limit=10_000)
        if pg.page_type in CURATED_PAGE_TYPES
        and pg.status != "superseded"
        and (pg.markdown or "").strip()
        and pg.normalized_title not in _AUTO_LIST_NORMALIZED
        and pg.title != "Ingested Sources"
    ]

    with get_ro_conn() as conn:
        existing_rows: dict[str, dict[str, Any]] = {}
        for pg in pages:
            ref = f"wiki:{pg.id}"
            row = conn.execute(
                """
                SELECT id, content, summary
                FROM fragments
                WHERE source_ref = ? AND superseded_by IS NULL
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (ref,),
            ).fetchone()
            if row is not None:
                existing_rows[ref] = dict(row)

    for pg in pages:
        ref = f"wiki:{pg.id}"
        summary = _page_summary(pg)
        existing = existing_rows.get(ref)
        if existing is None:
            if not dry_run:
                frag = frag_store.create(
                    content=pg.markdown,
                    summary=summary,
                    tags=[fragment_project, "wiki", pg.page_type],
                    source_type="manual",
                    source_ref=ref,
                    project=fragment_project,
                )
                if frag is not None:
                    _maybe_embed_fragment(frag.id)
            created += 1
            continue

        if existing["content"] == pg.markdown and (existing["summary"] or "") == summary:
            unchanged += 1
            continue

        if not dry_run:
            frag_store.update_fields(
                existing["id"],
                content=pg.markdown,
                summary=summary,
                review_state="approved",
            )
            _maybe_embed_fragment(existing["id"])
        updated += 1

    return {
        "ok": True,
        "project": p.to_dict(),
        "direction": "wiki-to-fragments",
        "dry_run": dry_run,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
    }


def _render_project_fragments_markdown(project_key: str, frags: list[frag_store.Fragment]) -> str:
    lines = [
        "# Project Fragments",
        "",
        f"Approved live memory fragments for `{project_key}` ({len(frags)} total).",
        "",
    ]
    project_frags = [f for f in frags if f.project == project_key]
    global_frags = [f for f in frags if f.project is None]
    for heading, group in (
        (f"Project ({project_key})", project_frags),
        ("Global", global_frags),
    ):
        if not group:
            continue
        lines.append(f"## {heading}")
        lines.append("")
        for f in group:
            summary = (
                f.summary or " ".join((f.content or "").split())[:120] or "(no summary)"
            ).strip()
            tag_suffix = f" `tags: {', '.join(f.tags)}`" if f.tags else ""
            lines.append(f"- `{f.id}` — {summary}{tag_suffix}")
        lines.append("")
    if not frags:
        lines.extend(["_(no eligible fragments found)_", ""])
    return "\n".join(lines).rstrip() + "\n"


def _sync_fragments_to_wiki(p: WikiProject, *, dry_run: bool) -> dict[str, Any]:
    frags = frag_store.list_all(
        project=p.project_key,
        scope="project",
        eligible_only=True,
        limit=200,
    )
    markdown = _render_project_fragments_markdown(p.project_key, frags)
    existing = storage.get_page_by_path(p.id, _PROJECT_FRAGMENTS_PATH)

    if existing is None:
        created, updated, unchanged = 1, 0, 0
    elif existing.markdown == markdown:
        created, updated, unchanged = 0, 0, 1
    else:
        created, updated, unchanged = 0, 1, 0

    page_dict: dict[str, Any] | None = existing.to_dict() if existing else None
    if not dry_run and (created or updated):
        page = storage.upsert_page(
            p.id,
            page_type="topic",
            title="Project Fragments",
            path=_PROJECT_FRAGMENTS_PATH,
            markdown=markdown,
            frontmatter={
                "title": "Project Fragments",
                "type": "topic",
                "project": p.project_key,
                "status": "current",
                "sources": [],
                "tags": ["topic", "fragments"],
                "summary": f"Synced summary of {len(frags)} approved fragments.",
            },
            status="current",
        )
        storage.append_log(
            p.id,
            kind="bridge-sync",
            title="Project Fragments",
            details=f"Synced {len(frags)} approved fragments into `{page.path}`.",
            page_id=page.id,
        )
        wiki_index.refresh(p)
        wiki_log.refresh(p)
        page_dict = page.to_dict()

    return {
        "ok": True,
        "project": p.to_dict(),
        "direction": "fragments-to-wiki",
        "dry_run": dry_run,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "fragment_count": len(frags),
        "path": _PROJECT_FRAGMENTS_PATH,
        "page": page_dict,
    }


def sync_fragments(
    project: str | None = None,
    *,
    direction: str = "wiki-to-fragments",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synchronize curated wiki pages and approved memory fragments."""
    if direction not in {"wiki-to-fragments", "fragments-to-wiki"}:
        raise ValueError(f"unsupported sync direction: {direction!r}")

    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None

    if direction == "wiki-to-fragments":
        return _sync_wiki_to_fragments(p, dry_run=dry_run)
    return _sync_fragments_to_wiki(p, dry_run=dry_run)
