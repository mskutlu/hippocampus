"""Query and file-answer helpers for database-backed wiki pages."""

from __future__ import annotations

import sys

from hippocampus import config
from hippocampus.wiki import index as wiki_index
from hippocampus.wiki import log as wiki_log
from hippocampus.wiki import projects, storage
from hippocampus.wiki.models import WikiPage

_RRF_K = 60


def _rrf(rank: int | None) -> float:
    return 1.0 / (_RRF_K + rank) if rank else 0.0


def _snippet(text: str, limit: int = 500) -> str:
    compact = " ".join(text.strip().split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "..."


def query(question: str, *, project: str | None = None, limit: int = 8) -> dict:
    """Search wiki pages via FTS5 + optional semantic RRF fusion."""
    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None

    limit = max(1, int(limit))
    pool_size = max(limit * 2, 16)
    fts_hits = storage.search_pages(p.id, question, limit=pool_size)
    fts_ranks: dict[str, int] = {page.id: idx + 1 for idx, page in enumerate(fts_hits)}
    pages_by_id: dict[str, WikiPage] = {page.id: page for page in fts_hits}

    semantic_ranks: dict[str, int] = {}
    semantic_scores: dict[str, float] = {}
    semantic_available = False
    if (question or "").strip():
        try:
            from hippocampus.embeddings import load_provider
            from hippocampus.embeddings.search import cosine

            provider = load_provider()
            if provider is not None:
                candidates = [
                    pg
                    for pg in storage.list_pages(p.id, limit=200)
                    if pg.page_type not in {"index", "log", "schema"}
                ]
                texts = [f"{pg.title}\n\n{pg.markdown}".strip() for pg in candidates]
                if candidates and any(texts):
                    vectors = provider.embed([question, *texts])
                    q_vec = [float(x) for x in vectors[0]]
                    scored: list[tuple[float, WikiPage]] = []
                    for pg, vec in zip(candidates, vectors[1:]):
                        sim = float(cosine(q_vec, [float(x) for x in vec]))
                        if sim > 0.0:
                            scored.append((sim, pg))
                    scored.sort(key=lambda item: (-item[0], item[1].path))
                    for idx, (sim, pg) in enumerate(scored[:pool_size]):
                        semantic_ranks[pg.id] = idx + 1
                        semantic_scores[pg.id] = sim
                        pages_by_id.setdefault(pg.id, pg)
                    semantic_available = bool(semantic_ranks)
        except Exception:
            semantic_available = False

    configured_weight = config.get_setting("semantic_weight")
    w_sem = float(0.5 if configured_weight is None else configured_weight)
    w_sem = max(0.0, min(1.0, w_sem))
    if not semantic_ranks:
        w_sem = 0.0
    elif not fts_ranks:
        w_sem = 1.0
    w_fts = 1.0 - w_sem

    all_ids = set(fts_ranks) | set(semantic_ranks)
    if all_ids:
        ranked_ids = sorted(
            all_ids,
            key=lambda pid: (
                -(_rrf(fts_ranks.get(pid)) * w_fts + _rrf(semantic_ranks.get(pid)) * w_sem),
                fts_ranks.get(pid, pool_size + 1),
                semantic_ranks.get(pid, pool_size + 1),
                pages_by_id[pid].path,
            ),
        )
        hits = [pages_by_id[pid] for pid in ranked_ids[:limit]]
    else:
        hits = storage.list_pages(p.id, limit=limit)

    source_records = {
        source.id: source.to_dict()
        for source in storage.sources_by_ids(
            p.id,
            [source_id for page in hits for source_id in page.sources],
        )
    }
    return {
        "ok": True,
        "project": p.to_dict(),
        "question": question,
        "count": len(hits),
        "semantic_available": semantic_available,
        "semantic_weight": round(w_sem, 2),
        "pages": [
            {
                "id": page.id,
                "title": page.title,
                "type": page.page_type,
                "path": page.path,
                "sources": page.sources,
                "source_records": [
                    source_records[source_id]
                    for source_id in page.sources
                    if source_id in source_records
                ],
                "snippet": _snippet(page.markdown),
            }
            for page in hits
        ],
    }


def file_answer(
    title: str,
    markdown: str | None = None,
    *,
    project: str | None = None,
    materialize: bool = False,
    source_ids: list[str] | None = None,
) -> dict:
    p, blocked = projects.require_project(project)
    if blocked:
        return blocked
    assert p is not None

    body = markdown if markdown is not None else sys.stdin.read()
    requested_sources = list(dict.fromkeys(source_ids or []))
    valid_sources = storage.sources_by_ids(p.id, requested_sources)
    valid_source_ids = [source.id for source in valid_sources]
    missing_sources = [source_id for source_id in requested_sources if source_id not in valid_source_ids]
    if missing_sources:
        return {
            "ok": False,
            "reason": "unknown_source_ids",
            "source_ids": missing_sources,
        }
    page = storage.upsert_page(
        p.id,
        page_type="analysis",
        title=title,
        markdown=body,
        frontmatter={
            "title": title,
            "type": "analysis",
            "project": p.project_key,
            "status": "current",
            "sources": valid_source_ids,
            "tags": ["analysis"],
            "summary": _snippet(body, 160),
        },
        status="current",
        source_ids=valid_source_ids,
    )
    storage.append_log(p.id, kind="query-filed", title=title, details=f"Filed analysis `{page.path}`.", page_id=page.id)
    idx = wiki_index.refresh(p)
    log_page = wiki_log.refresh(p)
    written: list[str] = []
    if materialize:
        from hippocampus.wiki import export

        written = export.materialize(p)["written_paths"]
    return {
        "ok": True,
        "project": p.to_dict(),
        "page": page.to_dict(),
        "pages_updated": [idx.to_dict(), log_page.to_dict()],
        "materialized": materialize,
        "written_paths": written,
    }
