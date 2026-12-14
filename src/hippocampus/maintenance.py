"""Operational health and cleanup helpers."""

from __future__ import annotations

from typing import Any

from hippocampus import config
from hippocampus.storage.db import get_conn, get_ro_conn
from hippocampus.storage import fragments as frag_store
from hippocampus.sync import obsidian_mirror
from hippocampus.utils import utc_now


def _fragment_file_ids() -> set[str]:
    if not config.FRAGMENTS_DIR.exists():
        return set()
    return {p.stem for p in config.FRAGMENTS_DIR.glob("frag_*.md") if p.is_file()}


def _db_fragment_ids() -> set[str]:
    with get_ro_conn() as conn:
        rows = conn.execute("SELECT id FROM fragments").fetchall()
    return {r["id"] for r in rows}


def health_snapshot(*, include_duplicates: bool = False) -> dict[str, Any]:
    """Return high-signal operational health metrics."""
    db_ids = _db_fragment_ids()
    file_ids = _fragment_file_ids()

    with get_ro_conn() as conn:
        fragments = conn.execute(
            """
            SELECT
              COUNT(*) AS total,
              SUM(pinned) AS pinned,
              SUM(CASE WHEN confidence >= 1.0 THEN 1 ELSE 0 END) AS maxed,
              ROUND(AVG(confidence), 6) AS avg_confidence
            FROM fragments
            """
        ).fetchone()
        sessions = conn.execute(
            """
            SELECT
              COUNT(*) AS total,
              SUM(CASE WHEN ended_at IS NULL THEN 1 ELSE 0 END) AS open,
              SUM(CASE WHEN l.session_id IS NULL AND a.session_id IS NULL AND t.session_id IS NULL THEN 1 ELSE 0 END) AS no_activity
            FROM sessions s
            LEFT JOIN (SELECT DISTINCT session_id FROM session_ledger) l ON l.session_id = s.id
            LEFT JOIN (SELECT DISTINCT session_id FROM session_accesses) a ON a.session_id = s.id
            LEFT JOIN (SELECT DISTINCT session_id FROM session_transcript) t ON t.session_id = s.id
            """
        ).fetchone()
        tags = conn.execute(
            """
            SELECT
              COUNT(*) AS distinct_tags,
              SUM(CASE WHEN n = 1 THEN 1 ELSE 0 END) AS singleton_tags
            FROM (SELECT tag, COUNT(*) AS n FROM fragment_tags GROUP BY tag)
            """
        ).fetchone()
        missing_embeddings = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM fragments f
            LEFT JOIN fragment_embeddings e ON e.fragment_id = f.id
            WHERE e.fragment_id IS NULL
            """
        ).fetchone()["n"]
        wiki_projects = conn.execute(
            "SELECT COUNT(*) AS n FROM wiki_projects"
        ).fetchone()["n"]
        wiki_pages = conn.execute(
            "SELECT COUNT(*) AS n FROM wiki_pages"
        ).fetchone()["n"]
        wiki_sources = conn.execute(
            "SELECT COUNT(*) AS n FROM wiki_sources"
        ).fetchone()["n"]

    duplicate_candidates: list[dict[str, Any]] = []
    if include_duplicates:
        try:
            from hippocampus.embeddings import dedup

            duplicate_candidates = [
                {"keeper": p.keeper, "loser": p.loser, "score": round(p.score, 4)}
                for p in dedup.find_duplicates(limit=20)
            ]
        except Exception:
            duplicate_candidates = []

    return {
        "fragments": {
            "total": int(fragments["total"] or 0),
            "pinned": int(fragments["pinned"] or 0),
            "max_confidence": int(fragments["maxed"] or 0),
            "average_confidence": fragments["avg_confidence"] or 0.0,
            "missing_embeddings": int(missing_embeddings or 0),
        },
        "sessions": {
            "total": int(sessions["total"] or 0),
            "open": int(sessions["open"] or 0),
            "no_activity": int(sessions["no_activity"] or 0),
        },
        "tags": {
            "distinct": int(tags["distinct_tags"] or 0),
            "singletons": int(tags["singleton_tags"] or 0),
        },
        "mirror": {
            "files": len(file_ids),
            "db_fragments": len(db_ids),
            "orphan_files": len(file_ids - db_ids),
            "missing_files": len(db_ids - file_ids),
        },
        "wiki": {
            "projects": int(wiki_projects or 0),
            "pages": int(wiki_pages or 0),
            "sources": int(wiki_sources or 0),
        },
        "duplicates": {
            "checked": include_duplicates,
            "candidates": duplicate_candidates,
        },
    }


def cleanup_sessions(*, dry_run: bool = True, max_age_hours: int | None = None) -> dict[str, Any]:
    """Close/delete no-activity sessions and close duplicate active contexts.

    V11: ended sessions whose only trace is `session_accesses` (hook injection
    noise) are also deleted once older than `max_age_hours`.
    """
    now = utc_now()
    age_hours = (
        int(config.get_setting("session_cleanup_age_hours") or 0)
        if max_age_hours is None
        else int(max_age_hours)
    )
    with get_conn() as conn:
        empty_open = conn.execute(
            """
            SELECT s.id
            FROM sessions s
            LEFT JOIN (SELECT DISTINCT session_id FROM session_ledger) l ON l.session_id = s.id
            LEFT JOIN (SELECT DISTINCT session_id FROM session_accesses) a ON a.session_id = s.id
            LEFT JOIN (SELECT DISTINCT session_id FROM session_transcript) t ON t.session_id = s.id
            WHERE s.ended_at IS NULL
              AND l.session_id IS NULL
              AND a.session_id IS NULL
              AND t.session_id IS NULL
            """
        ).fetchall()
        empty_ended = conn.execute(
            """
            SELECT s.id
            FROM sessions s
            LEFT JOIN (SELECT DISTINCT session_id FROM session_ledger) l ON l.session_id = s.id
            LEFT JOIN (SELECT DISTINCT session_id FROM session_accesses) a ON a.session_id = s.id
            LEFT JOIN (SELECT DISTINCT session_id FROM session_transcript) t ON t.session_id = s.id
            WHERE s.ended_at IS NOT NULL
              AND l.session_id IS NULL
              AND a.session_id IS NULL
              AND t.session_id IS NULL
            """
        ).fetchall()
        stale_ended = conn.execute(
            """
            SELECT s.id
            FROM sessions s
            WHERE s.ended_at IS NOT NULL
              AND s.started_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
              AND NOT EXISTS (SELECT 1 FROM session_ledger l WHERE l.session_id = s.id)
              AND NOT EXISTS (SELECT 1 FROM session_transcript t WHERE t.session_id = s.id)
            """,
            (f"-{age_hours} hours",),
        ).fetchall() if age_hours > 0 else []
        duplicate_open = conn.execute(
            """
            SELECT id
            FROM (
                SELECT
                  id,
                  ROW_NUMBER() OVER (
                    PARTITION BY client, session_key
                    ORDER BY started_at DESC
                  ) AS rn
                FROM sessions
                WHERE ended_at IS NULL
            )
            WHERE rn > 1
            """
        ).fetchall()

        if not dry_run:
            conn.executemany(
                "UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                [(now, r["id"]) for r in empty_open],
            )
            conn.executemany(
                "UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                [(now, r["id"]) for r in duplicate_open],
            )
            conn.executemany(
                "DELETE FROM sessions WHERE id = ?",
                [(r["id"],) for r in empty_ended],
            )
            conn.executemany(
                "DELETE FROM sessions WHERE id = ?",
                [(r["id"],) for r in stale_ended],
            )

    return {
        "dry_run": dry_run,
        "closed_empty_open": len(empty_open),
        "closed_duplicate_open_contexts": len(duplicate_open),
        "deleted_empty_ended": len(empty_ended),
        "deleted_stale_ended": len(stale_ended),
    }


def reconcile_mirror(*, dry_run: bool = True) -> dict[str, Any]:
    """Make the markdown mirror match SQLite canonical state."""
    db_ids = _db_fragment_ids()
    file_ids = _fragment_file_ids()
    orphan_ids = sorted(file_ids - db_ids)
    missing_ids = sorted(db_ids - file_ids)

    removed = 0
    written = 0
    if not dry_run:
        for fid in orphan_ids:
            path = config.FRAGMENTS_DIR / f"{fid}.md"
            if path.exists():
                path.unlink()
                removed += 1
        for fid in missing_ids:
            frag = frag_store.get(fid)
            if frag is None:
                continue
            obsidian_mirror.write_fragment(frag.to_dict())
            written += 1

    return {
        "dry_run": dry_run,
        "orphan_files": len(orphan_ids),
        "missing_files": len(missing_ids),
        "removed_orphan_files": removed,
        "written_missing_files": written,
        "orphan_sample": orphan_ids[:20],
        "missing_sample": missing_ids[:20],
    }


# ---------------------------------------------------------------------------
# V11 — audit, purge-noise, daily maintenance
# ---------------------------------------------------------------------------

AUDIT_THRESHOLDS: dict[str, float] = {
    "noise_fragments_max": 0,
    "saturated_ratio_max": 0.30,
    "embedding_coverage_min": 0.98,
    "stale_sessions_max": 100,
    "oversized_fragments_max": 0,
}


def _noise_pattern_sql() -> tuple[str, list[str]]:
    """WHERE clause matching fragments that carry hook/task markup."""
    clauses = ["content LIKE ?", "summary LIKE ?"]
    params = ["%<task-notification>%", "%<task-notification>%"]
    for marker in ("<system-reminder>", "<task-id>"):
        clauses.append("content LIKE ?")
        params.append(f"%{marker}%")
    return "(" + " OR ".join(clauses) + ")", params


def audit() -> dict[str, Any]:
    """Memory-health report. `ok` is False when any threshold is breached."""
    where, params = _noise_pattern_sql()
    max_chars = int(config.get_setting("distill_max_chars") or 4000)
    age_hours = int(config.get_setting("session_cleanup_age_hours") or 24)
    with get_ro_conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM fragments").fetchone()["n"]
        noise = conn.execute(f"SELECT COUNT(*) AS n FROM fragments WHERE {where}", params).fetchone()["n"]
        saturated = conn.execute("SELECT COUNT(*) AS n FROM fragments WHERE confidence >= 1.0").fetchone()["n"]
        oversized = conn.execute(
            "SELECT COUNT(*) AS n FROM fragments WHERE length(content) > ?", (max_chars,)
        ).fetchone()["n"]
        embedded = conn.execute(
            "SELECT COUNT(*) AS n FROM fragment_embeddings e JOIN fragments f ON f.id = e.fragment_id"
        ).fetchone()["n"]
        never_accessed = conn.execute("SELECT COUNT(*) AS n FROM fragments WHERE accessed = 0").fetchone()["n"]
        candidates = conn.execute(
            "SELECT COUNT(*) AS n FROM fragments WHERE review_state = 'candidate'"
        ).fetchone()["n"]
        sessions_total = conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]
        stale_sessions = conn.execute(
            """
            SELECT COUNT(*) AS n FROM sessions s
            WHERE s.started_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
              AND NOT EXISTS (SELECT 1 FROM session_ledger l WHERE l.session_id = s.id)
            """,
            (f"-{age_hours} hours",),
        ).fetchone()["n"]
        feedback_rows = conn.execute("SELECT COUNT(*) AS n FROM feedback_log").fetchone()["n"]
        boosts_7d = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT fragment_id) AS d FROM feedback_log "
            "WHERE kind = 'boost' AND created_at > strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-7 days')"
        ).fetchone()
        top_accessed = conn.execute(
            "SELECT id, accessed FROM fragments ORDER BY accessed DESC LIMIT 1"
        ).fetchone()
        distinct_tags = conn.execute("SELECT COUNT(DISTINCT tag) AS n FROM fragment_tags").fetchone()["n"]
        db_bytes = conn.execute("SELECT page_count * page_size AS b FROM pragma_page_count(), pragma_page_size()").fetchone()["b"]

    saturated_ratio = (saturated / total) if total else 0.0
    embedding_coverage = (embedded / total) if total else 1.0
    metrics = {
        "fragments_total": total,
        "noise_fragments": noise,
        "saturated_fragments": saturated,
        "saturated_ratio": round(saturated_ratio, 4),
        "oversized_fragments": oversized,
        "never_accessed_fragments": never_accessed,
        "candidate_fragments": candidates,
        "embedding_coverage": round(embedding_coverage, 4),
        "distinct_tags": distinct_tags,
        "sessions_total": sessions_total,
        "stale_sessions": stale_sessions,
        "feedback_rows": feedback_rows,
        "boosts_last_7d": int(boosts_7d["n"] or 0),
        "distinct_fragments_boosted_7d": int(boosts_7d["d"] or 0),
        "top_accessed": dict(top_accessed) if top_accessed else None,
        "db_bytes": int(db_bytes or 0),
    }
    breaches: list[str] = []
    if noise > AUDIT_THRESHOLDS["noise_fragments_max"]:
        breaches.append(f"noise_fragments={noise} > {AUDIT_THRESHOLDS['noise_fragments_max']}")
    if saturated_ratio > AUDIT_THRESHOLDS["saturated_ratio_max"]:
        breaches.append(f"saturated_ratio={saturated_ratio:.2f} > {AUDIT_THRESHOLDS['saturated_ratio_max']}")
    if total and embedding_coverage < AUDIT_THRESHOLDS["embedding_coverage_min"]:
        breaches.append(f"embedding_coverage={embedding_coverage:.2f} < {AUDIT_THRESHOLDS['embedding_coverage_min']}")
    if stale_sessions > AUDIT_THRESHOLDS["stale_sessions_max"]:
        breaches.append(f"stale_sessions={stale_sessions} > {AUDIT_THRESHOLDS['stale_sessions_max']}")
    if oversized > AUDIT_THRESHOLDS["oversized_fragments_max"]:
        breaches.append(f"oversized_fragments={oversized} > {AUDIT_THRESHOLDS['oversized_fragments_max']}")
    return {"ok": not breaches, "breaches": breaches, "metrics": metrics, "thresholds": AUDIT_THRESHOLDS}


def purge_noise(*, dry_run: bool = True) -> dict[str, Any]:
    """Delete markup fragments and shrink oversized session summaries.

    Takes a backup first unless dry_run. Oversized session-summary fragments
    are re-rendered from their ledger when the source session still exists,
    otherwise cut at `distill_max_chars`.
    """
    from hippocampus.storage import backup, ledger as ledger_store

    where, params = _noise_pattern_sql()
    max_chars = int(config.get_setting("distill_max_chars") or 4000)
    with get_ro_conn() as conn:
        noise_ids = [r["id"] for r in conn.execute(f"SELECT id FROM fragments WHERE {where}", params).fetchall()]
        oversized = [
            dict(r)
            for r in conn.execute(
                "SELECT id, source_type, source_ref, summary, content FROM fragments "
                "WHERE length(content) > ?",
                (max_chars,),
            ).fetchall()
        ]

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "deleted_noise": len(noise_ids),
        "rerendered": 0,
        "truncated": 0,
        "backup": None,
    }
    if dry_run:
        return result

    result["backup"] = backup.create(prefix="pre-purge")["path"]
    for fid in noise_ids:
        frag_store.delete(fid)

    from hippocampus.services import memory as memory_svc

    for row in oversized:
        if row["id"] in noise_ids:
            continue
        new_content: str | None = None
        if row["source_type"] == "session-summary" and row["source_ref"]:
            try:
                entries = ledger_store.current_entries(row["source_ref"])
            except Exception:
                entries = []
            if entries:
                new_content = memory_svc.render_ledger_as_fragment(entries, explicit_summary=row["summary"])
                result["rerendered"] += 1
        if new_content is None:
            new_content = row["content"][: max_chars - 1].rstrip() + "…"
            result["truncated"] += 1
        frag_store.update_fields(row["id"], content=new_content)
        try:
            from hippocampus.embeddings import search as semantic_search

            semantic_search.upsert_for_fragment(row["id"])
        except Exception:
            pass
    return result


def prune_accreted_tags(*, dry_run: bool = True) -> dict[str, Any]:
    """Remove tags that old boosts copied from recall context tags.

    A tag is pruned when feedback_log holds a `boost` for that fragment whose
    reason equals the tag, or when it carries a pipeline prefix that
    `clean_tags` rejects. Takes a backup first unless dry_run.
    """
    from collections import Counter

    from hippocampus.storage import backup

    with get_ro_conn() as conn:
        rows = conn.execute(
            "SELECT fragment_id, tag, EXISTS ("
            "  SELECT 1 FROM feedback_log fl WHERE fl.fragment_id = ft.fragment_id"
            "  AND fl.kind = 'boost' AND trim(fl.reason) = ft.tag"
            ") AS boosted FROM fragment_tags ft"
        ).fetchall()

    removals: dict[str, list[str]] = {}
    reasons: Counter[str] = Counter()
    for r in rows:
        if r["tag"].startswith(frag_store.PIPELINE_TAG_PREFIXES):
            reasons["pipeline-prefix"] += 1
        elif r["boosted"]:
            reasons["boost-provenance"] += 1
        else:
            continue
        removals.setdefault(r["fragment_id"], []).append(r["tag"])

    tag_counts = Counter(t for tags in removals.values() for t in tags)
    result: dict[str, Any] = {
        "dry_run": dry_run,
        "fragments": len(removals),
        "tag_assignments": sum(tag_counts.values()),
        "by_reason": dict(reasons),
        "top_tags": tag_counts.most_common(20),
        "backup": None,
    }
    if dry_run or not removals:
        return result

    result["backup"] = backup.create(prefix="pre-tag-prune")["path"]
    for fid, tags in removals.items():
        frag_store.update_fields(fid, remove_tags=tags)
    return result


def run_daily_maintenance(*, dry_run: bool = False) -> dict[str, Any]:
    """Backup, archive, clean sessions/transcripts/handoffs, reconcile mirror, vacuum, and reindex."""
    from hippocampus import handoff
    from hippocampus.dynamics import archive as archive_dyn
    from hippocampus.storage import backup, feedback, transcript as transcript_store

    out: dict[str, Any] = {"dry_run": dry_run}
    out["backup"] = {"skipped": True} if dry_run else backup.create(prefix="hippocampus")
    out["archive"] = archive_dyn.run_archive_cycle(dry_run=dry_run).as_dict()
    out["sessions"] = cleanup_sessions(dry_run=dry_run)
    days = int(config.get_setting("feedback_retention_days") or 0)
    out["feedback_pruned"] = 0 if dry_run else feedback.prune(days)
    t_days = int(config.get_setting("transcript_retention_days") or 0)
    out["transcripts_pruned"] = (
        0 if (dry_run or t_days <= 0) else transcript_store.purge(older_than_days=t_days)
    )
    out["handoffs"] = handoff.prune_orphans(dry_run=dry_run)
    out["mirror"] = reconcile_mirror(dry_run=dry_run)
    if not dry_run:
        from hippocampus.storage import db as _db

        out["vacuum_reclaimed_bytes"] = _db.vacuum()
    try:
        from hippocampus.embeddings import search as semantic_search

        out["reindex"] = {"skipped": True} if dry_run else semantic_search.reindex(force=False)
    except Exception as exc:  # embeddings optional
        out["reindex"] = {"error": str(exc)}
    return out


def doctor_fix() -> dict[str, Any]:
    """Perform safe one-command remediation across DB, mirror, embeddings, and client rules."""
    from hippocampus.clients import injector
    from hippocampus.storage import db

    config.ensure_dirs()
    db.init_db()
    mirror_res = reconcile_mirror(dry_run=False)
    try:
        from hippocampus.embeddings import search as semantic_search

        reindex_res = semantic_search.reindex(force=False)
    except Exception as exc:  # embeddings optional / unavailable
        reindex_res = {"error": str(exc)}
    inject_res = injector.inject_all(commit=True)
    return {
        "ok": True,
        "mirror": mirror_res,
        "reindex": reindex_res,
        "inject": inject_res,
    }


def radar(*, low: float = 0.80, high: float = 0.95, limit: int = 25) -> dict[str, Any]:
    """Return potential contradiction pairs and high-hurt potentially stale fragments."""
    try:
        from hippocampus.embeddings import dedup

        contradictions = dedup.find_contradiction_candidates(low=low, high=high, limit=limit)
    except Exception:
        contradictions = []

    capped = max(0, int(limit))
    with get_ro_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, summary, project, confidence, helped_count, hurt_count, accessed, review_state
            FROM fragments
            WHERE superseded_by IS NULL
              AND (hurt_count >= 2 OR (hurt_count > 0 AND hurt_count > helped_count))
            ORDER BY hurt_count DESC, confidence ASC
            LIMIT ?
            """,
            (capped,),
        ).fetchall()

    high_hurt = [
        {
            "id": r["id"],
            "summary": r["summary"] or "",
            "project": r["project"],
            "confidence": round(float(r["confidence"]), 6),
            "helped_count": int(r["helped_count"]),
            "hurt_count": int(r["hurt_count"]),
            "accessed": int(r["accessed"]),
            "review_state": r["review_state"],
        }
        for r in rows
    ]
    return {
        "contradictions": contradictions,
        "high_hurt": high_hurt,
        "counts": {
            "contradictions": len(contradictions),
            "high_hurt": len(high_hurt),
        },
    }
