"""Fragment CRUD + tag management + full-text search.

Every mutation fires the mirror sync hook so the Obsidian mirror stays
consistent with SQLite. The hook is injected (not forced on callers) so unit
tests can run without the vault directory.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence

from ulid import ULID

from hippocampus import config
from hippocampus.storage.db import get_conn, get_ro_conn

# Callback signature: fn(fragment_dict) -> None. Set by the sync module.
_mirror_write_hook: Callable[[dict], None] | None = None
_mirror_delete_hook: Callable[[str], None] | None = None
_mirror_archive_hook: Callable[[str], None] | None = None


def register_mirror_hooks(
    *,
    write: Callable[[dict], None] | None = None,
    delete: Callable[[str], None] | None = None,
    archive: Callable[[str], None] | None = None,
) -> None:
    """Install mirror sync callbacks. Call once at process start."""
    global _mirror_write_hook, _mirror_delete_hook, _mirror_archive_hook
    if write is not None:
        _mirror_write_hook = write
    if delete is not None:
        _mirror_delete_hook = delete
    if archive is not None:
        _mirror_archive_hook = archive


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


PIPELINE_TAG_PREFIXES = ("log_progress_auto:", "log_progress:", "trigger:", "client:", "cluster:")

AUTO_SOURCE_TYPES = ("session-summary", "auto-remembered", "dream")


# Producers whose output must not come back after a human rejected it.
REJECTABLE_SOURCE_TYPES = AUTO_SOURCE_TYPES + ("auto-observed",)


def _fact_hash(content: str) -> str:
    return hashlib.sha256(" ".join(content.lower().split()).encode()).hexdigest()


def record_rejection(fragment: "Fragment") -> None:
    """Remember a human-rejected fact so automatic producers skip it (see `create`)."""
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO rejected_facts(project, fact_hash, summary, source_type) VALUES (?, ?, ?, ?)",
            (fragment.project or "", _fact_hash(fragment.content), fragment.summary or "", fragment.source_type),
        )


def list_rejected() -> list[dict]:
    with get_ro_conn() as conn:
        rows = conn.execute("SELECT * FROM rejected_facts ORDER BY rejected_at DESC").fetchall()
    return [dict(r) for r in rows]


def clear_rejected(hash_prefix: str) -> int:
    """Remove tombstones whose hash starts with `hash_prefix`; returns how many."""
    with get_conn() as conn:
        return conn.execute(
            "DELETE FROM rejected_facts WHERE fact_hash LIKE ? || '%'", (hash_prefix,)
        ).rowcount


def default_review_state(source_type: str | None, pinned: bool = False) -> str:
    """Auto-generated fragments wait for review; a pin counts as approval."""
    return "candidate" if source_type in AUTO_SOURCE_TYPES and not pinned else "approved"


def clean_tags(tags: Iterable[str]) -> list[str]:
    """Drop machine tags that describe the pipeline, not the knowledge (V11)."""
    out: list[str] = []
    for t in tags:
        t = (t or "").strip()
        if not t or t.startswith(PIPELINE_TAG_PREFIXES):
            continue
        out.append(t)
    return out


@dataclass
class Fragment:
    id: str
    content: str
    summary: str = ""
    source_type: str = "manual"
    source_ref: str | None = None
    confidence: float = config.CONFIDENCE_INIT
    accessed: int = 0
    last_accessed_at: str | None = None
    created_at: str = ""
    updated_at: str = ""
    pinned: bool = False
    below_threshold_since: str | None = None
    project: str | None = None
    review_state: str = "approved"
    superseded_by: str | None = None
    helped_count: int = 0
    hurt_count: int = 0
    evidence_at: str | None = None
    tags: list[str] = field(default_factory=list)
    associated_with: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "content": self.content,
            "summary": self.summary,
            "source_type": self.source_type,
            "source_ref": self.source_ref,
            "confidence": round(self.confidence, 6),
            "accessed": self.accessed,
            "last_accessed_at": self.last_accessed_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pinned": self.pinned,
            "below_threshold_since": self.below_threshold_since,
            "project": self.project,
            "review_state": self.review_state,
            "superseded_by": self.superseded_by,
            "helped_count": self.helped_count,
            "hurt_count": self.hurt_count,
            "evidence_at": self.evidence_at,
            "tags": list(self.tags),
            "associated_with": list(self.associated_with),
        }


def _row_to_fragment(row: sqlite3.Row, tags: list[str], assoc: list[str]) -> Fragment:
    return Fragment(
        id=row["id"],
        content=row["content"],
        summary=row["summary"] or "",
        source_type=row["source_type"],
        source_ref=row["source_ref"],
        confidence=float(row["confidence"]),
        accessed=int(row["accessed"]),
        last_accessed_at=row["last_accessed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        pinned=bool(row["pinned"]),
        below_threshold_since=row["below_threshold_since"],
        project=row["project"] if "project" in row.keys() else None,
        review_state=row["review_state"],
        superseded_by=row["superseded_by"],
        helped_count=int(row["helped_count"]),
        hurt_count=int(row["hurt_count"]),
        evidence_at=row["evidence_at"],
        tags=tags,
        associated_with=assoc,
    )


def scope_clause(project: str | None, scope: str, alias: str = "f") -> tuple[str, list]:
    """SQL filter for project scoping (V11).

    scope='all'     -> no filter
    scope='global'  -> project IS NULL
    scope='project' -> project = ? OR project IS NULL   (falls back to global when project is None)
    """
    col = f"{alias}.project" if alias else "project"
    if scope == "all":
        return "", []
    if scope == "global" or project is None:
        return f" AND {col} IS NULL", []
    return f" AND ({col} = ? OR {col} IS NULL)", [project]


_SQL_CHUNK = 900


def _fetch_tags(conn: sqlite3.Connection, fragment_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT tag FROM fragment_tags WHERE fragment_id = ? ORDER BY tag",
        (fragment_id,),
    ).fetchall()
    return [r["tag"] for r in rows]


def _fetch_tags_map(conn: sqlite3.Connection, ids: Sequence[str]) -> dict[str, list[str]]:
    """Batch-fetch sorted tags for `ids` (chunked to stay within SQLite variable limits)."""
    if not ids:
        return {}
    unique_ids = list(dict.fromkeys(ids))
    out: dict[str, list[str]] = {fid: [] for fid in unique_ids}
    for i in range(0, len(unique_ids), _SQL_CHUNK):
        chunk = unique_ids[i : i + _SQL_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT fragment_id, tag FROM fragment_tags WHERE fragment_id IN ({placeholders}) ORDER BY fragment_id, tag",
            chunk,
        ).fetchall()
        for r in rows:
            out[r["fragment_id"]].append(r["tag"])
    return out


def _fetch_associations(conn: sqlite3.Connection, fragment_id: str, limit: int = 20) -> list[str]:
    # Two indexed lookups instead of an OR that forces a full scan.
    rows = conn.execute(
        """
        SELECT other FROM (
            SELECT fragment_b AS other, weight FROM associations WHERE fragment_a = ?
            UNION ALL
            SELECT fragment_a AS other, weight FROM associations WHERE fragment_b = ?
        )
        ORDER BY weight DESC
        LIMIT ?
        """,
        (fragment_id, fragment_id, limit),
    ).fetchall()
    return [r["other"] for r in rows]


def _fetch_associations_map(
    conn: sqlite3.Connection, ids: Sequence[str], limit: int = 20
) -> dict[str, list[str]]:
    """Batch-fetch top `limit` associated fragment IDs per fragment, ordered by weight desc."""
    if not ids:
        return {}
    unique_ids = list(dict.fromkeys(ids))
    if limit <= 0:
        return {fid: [] for fid in unique_ids}
    buckets: dict[str, list[tuple[float, str]]] = {fid: [] for fid in unique_ids}
    for i in range(0, len(unique_ids), _SQL_CHUNK):
        chunk = unique_ids[i : i + _SQL_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for sql in (
            f"SELECT fragment_a AS fid, fragment_b AS other, weight FROM associations WHERE fragment_a IN ({placeholders})",
            f"SELECT fragment_b AS fid, fragment_a AS other, weight FROM associations WHERE fragment_b IN ({placeholders})",
        ):
            for r in conn.execute(sql, chunk).fetchall():
                buckets[r["fid"]].append((float(r["weight"]), r["other"]))
    return {
        fid: [other for _, other in sorted(edges, key=lambda pair: -pair[0])[:limit]]
        for fid, edges in buckets.items()
    }


def create(
    content: str,
    summary: str = "",
    tags: Sequence[str] = (),
    source_type: str = "manual",
    source_ref: str | None = None,
    pinned: bool = False,
    project: str | None = None,
) -> Fragment | None:
    """Insert a new fragment. Returns the hydrated Fragment.

    Returns None when an automatic producer re-creates a fact a human rejected
    in this project; a manual create of the same text clears that rejection.

    v1.6.0: incoming tags are funnelled through `tag_canonical.canonicalize`
    before insert. A new tag that has > tag_canonicalize_threshold string
    similarity to an existing tag is replaced with the existing one. Stops
    the long-tail of singleton tags (`bryntum-upgrade`, `phase-1`, …).
    """
    fid = f"frag_{ULID()}"
    now = _utc_now()

    # Canonicalize tags BEFORE opening the write transaction so the read
    # query against fragment_tags doesn't fight for the write lock.
    canonical_tags: list[str] = []
    tags = clean_tags(tags)
    if tags:
        try:
            from hippocampus.storage import tag_canonical
            canonical_tags = tag_canonical.canonicalize(tags)
        except Exception:
            canonical_tags = list(tags)

    with get_conn() as conn:
        key = (project or "", _fact_hash(content))
        if source_type == "manual":
            conn.execute("DELETE FROM rejected_facts WHERE project = ? AND fact_hash = ?", key)
        elif source_type in REJECTABLE_SOURCE_TYPES and conn.execute(
            "SELECT 1 FROM rejected_facts WHERE project = ? AND fact_hash = ?", key
        ).fetchone():
            return None
        conn.execute(
            """
            INSERT INTO fragments
                (id, content, summary, source_type, source_ref,
                 confidence, accessed, created_at, updated_at, pinned, project, review_state)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
            """,
            (fid, content, summary, source_type, source_ref,
             config.CONFIDENCE_INIT, now, now, 1 if pinned else 0, project,
             default_review_state(source_type, pinned)),
        )
        if canonical_tags:
            conn.executemany(
                "INSERT OR IGNORE INTO fragment_tags(fragment_id, tag) VALUES (?, ?)",
                [(fid, t) for t in canonical_tags],
            )
        row = conn.execute("SELECT * FROM fragments WHERE id = ?", (fid,)).fetchone()
        frag_tags = _fetch_tags(conn, fid)

    fragment = _row_to_fragment(row, frag_tags, [])
    if _mirror_write_hook:
        _mirror_write_hook(fragment.to_dict())
    return fragment


def get(fragment_id: str) -> Fragment | None:
    with get_ro_conn() as conn:
        row = conn.execute("SELECT * FROM fragments WHERE id = ?", (fragment_id,)).fetchone()
        if not row:
            return None
        tags = _fetch_tags(conn, fragment_id)
        assoc = _fetch_associations(conn, fragment_id)
    return _row_to_fragment(row, tags, assoc)


def update_fields(
    fragment_id: str,
    *,
    content: str | None = None,
    summary: str | None = None,
    confidence: float | None = None,
    accessed_delta: int = 0,
    last_accessed_at: str | None = None,
    pinned: bool | None = None,
    below_threshold_since: str | None | bool = False,  # False = don't touch, None = clear, str = set
    add_tags: Sequence[str] = (),
    remove_tags: Sequence[str] = (),
    project: str | None | bool = False,  # False = don't touch, None = global, str = set
    review_state: str | None = None,
    superseded_by: str | None = None,
    helped_delta: int = 0,
    hurt_delta: int = 0,
    evidence_at: str | None = None,
) -> Fragment | None:
    """Partial update. Mirror is refreshed after the transaction commits."""
    sets: list[str] = []
    params: list = []

    if project is not False:
        sets.append("project = ?")
        params.append(project)

    if content is not None:
        sets.append("content = ?")
        params.append(content)
    if summary is not None:
        sets.append("summary = ?")
        params.append(summary)
    if confidence is not None:
        bounded = max(config.CONFIDENCE_MIN, min(config.CONFIDENCE_MAX, confidence))
        sets.append("confidence = ?")
        params.append(bounded)
    if accessed_delta:
        sets.append("accessed = accessed + ?")
        params.append(accessed_delta)
    if last_accessed_at is not None:
        sets.append("last_accessed_at = ?")
        params.append(last_accessed_at)
    if pinned is not None:
        sets.append("pinned = ?")
        params.append(1 if pinned else 0)
    if below_threshold_since is not False:  # explicit None or str
        sets.append("below_threshold_since = ?")
        params.append(below_threshold_since)
    if review_state is not None:
        sets.append("review_state = ?")
        params.append(review_state)
    if superseded_by is not None:
        sets.append("superseded_by = ?")
        params.append(superseded_by)
    if helped_delta:
        sets.append("helped_count = helped_count + ?")
        params.append(helped_delta)
    if hurt_delta:
        sets.append("hurt_count = hurt_count + ?")
        params.append(hurt_delta)
    if evidence_at is not None:
        sets.append("evidence_at = ?")
        params.append(evidence_at)

    add_tags = clean_tags(add_tags)
    if add_tags:
        try:
            from hippocampus.storage import tag_canonical
            add_tags = tag_canonical.canonicalize(add_tags)
        except Exception:
            add_tags = list(add_tags)

    # updated_at tracks content edits only; boosts/decay leave it alone so the
    # sync merge rule "newer updated_at wins" orders real edits (V11).
    content_edit = any(
        v is not None for v in (content, summary, pinned, review_state, superseded_by)
    ) or project is not False or bool(add_tags) or bool(remove_tags)
    if content_edit:
        sets.append("updated_at = ?")
        params.append(_utc_now())

    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM fragments WHERE id = ?", (fragment_id,)).fetchone():
            return None
        if sets:
            params.append(fragment_id)
            conn.execute(f"UPDATE fragments SET {', '.join(sets)} WHERE id = ?", params)
        if add_tags:
            conn.executemany(
                "INSERT OR IGNORE INTO fragment_tags(fragment_id, tag) VALUES (?, ?)",
                [(fragment_id, t) for t in add_tags],
            )
        if remove_tags:
            conn.executemany(
                "DELETE FROM fragment_tags WHERE fragment_id = ? AND tag = ?",
                [(fragment_id, t) for t in remove_tags],
            )
        row = conn.execute("SELECT * FROM fragments WHERE id = ?", (fragment_id,)).fetchone()
        if not row:
            return None
        tags = _fetch_tags(conn, fragment_id)
        assoc = _fetch_associations(conn, fragment_id)

    fragment = _row_to_fragment(row, tags, assoc)
    if _mirror_write_hook:
        _mirror_write_hook(fragment.to_dict())
    return fragment


def delete(fragment_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM fragments WHERE id = ?", (fragment_id,))
        deleted = cur.rowcount > 0
    if deleted and _mirror_delete_hook:
        _mirror_delete_hook(fragment_id)
    return deleted


def archive(fragment_id: str) -> bool:
    """Move a fragment's mirror file to archive dir and delete from DB."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM fragments WHERE id = ?", (fragment_id,))
        deleted = cur.rowcount > 0
    if deleted and _mirror_archive_hook:
        _mirror_archive_hook(fragment_id)
    return deleted


def search_fts(
    query: str,
    limit: int = 20,
    min_confidence: float = 0.0,
    *,
    project: str | None = None,
    scope: str = "all",
) -> list[Fragment]:
    """Full-text search. Returns ordered by FTS rank first, then confidence."""
    if not query.strip():
        return []
    clause, extra = scope_clause(project, scope)
    with get_ro_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT f.*
            FROM fragments_fts
            JOIN fragments f ON f.rowid = fragments_fts.rowid
            WHERE fragments_fts MATCH ?
              AND f.confidence >= ?
              AND f.superseded_by IS NULL{clause}
            ORDER BY fragments_fts.rank, f.confidence DESC
            LIMIT ?
            """,
            (query, min_confidence, *extra, limit),
        ).fetchall()
        ids = [row["id"] for row in rows]
        tags_map = _fetch_tags_map(conn, ids)
        assoc_map = _fetch_associations_map(conn, ids)
    return [
        _row_to_fragment(row, tags_map.get(row["id"], []), assoc_map.get(row["id"], []))
        for row in rows
    ]


def list_by_tag(tag: str, limit: int = 50) -> list[Fragment]:
    with get_ro_conn() as conn:
        rows = conn.execute(
            """
            SELECT f.*
            FROM fragments f
            JOIN fragment_tags t ON t.fragment_id = f.id
            WHERE t.tag = ?
            ORDER BY f.confidence DESC
            LIMIT ?
            """,
            (tag, limit),
        ).fetchall()
        ids = [row["id"] for row in rows]
        tags_map = _fetch_tags_map(conn, ids)
        assoc_map = _fetch_associations_map(conn, ids)
    return [
        _row_to_fragment(row, tags_map.get(row["id"], []), assoc_map.get(row["id"], []))
        for row in rows
    ]


def list_all(
    min_confidence: float = 0.0,
    limit: int = 200,
    include_pinned: bool = True,
    *,
    project: str | None = None,
    scope: str = "all",
    eligible_only: bool = False,
) -> list[Fragment]:
    query = "SELECT * FROM fragments WHERE confidence >= ?"
    params: list = [min_confidence]
    if not include_pinned:
        query += " AND pinned = 0"
    if eligible_only:
        query += " AND review_state = 'approved' AND superseded_by IS NULL"
    clause, extra = scope_clause(project, scope, alias="")
    query += clause
    params.extend(extra)
    query += " ORDER BY confidence DESC, last_accessed_at DESC LIMIT ?"
    params.append(limit)
    with get_ro_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        tags_map = _fetch_tags_map(conn, [row["id"] for row in rows])
    return [_row_to_fragment(row, tags_map.get(row["id"], []), []) for row in rows]


def count() -> int:
    with get_ro_conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM fragments").fetchone()
    return int(row["n"])


def iter_all() -> Iterable[Fragment]:
    """Stream every fragment (used by decay/archive loops)."""
    with get_ro_conn() as conn:
        rows = conn.execute("SELECT * FROM fragments").fetchall()
        tags_map = _fetch_tags_map(conn, [row["id"] for row in rows])
        frags = [_row_to_fragment(row, tags_map.get(row["id"], []), []) for row in rows]
    yield from frags


def ids_in_scope(project: str | None, scope: str) -> set[str] | None:
    """Fragment ids visible in scope, or None when everything is visible."""
    if scope == "all":
        return None
    clause, extra = scope_clause(project, scope, alias="")
    with get_ro_conn() as conn:
        rows = conn.execute(f"SELECT id FROM fragments WHERE 1=1{clause}", extra).fetchall()
    return {r["id"] for r in rows}


def project_counts() -> dict[str, int]:
    with get_ro_conn() as conn:
        rows = conn.execute(
            "SELECT COALESCE(project, '') AS p, COUNT(*) AS n FROM fragments GROUP BY p ORDER BY n DESC"
        ).fetchall()
    return {r["p"] or "(global)": int(r["n"]) for r in rows}


def curated_ids(project: str | None) -> set[str]:
    """Live approved or dream fragment ids of exactly `project` (None = global)."""
    with get_ro_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM fragments WHERE project IS ? AND superseded_by IS NULL"
            " AND (review_state = 'approved' OR source_type = 'dream')",
            (project,),
        ).fetchall()
    return {r["id"] for r in rows}


def list_candidates(limit: int = 50, source_type: str | Sequence[str] | None = None) -> list[Fragment]:
    """Live fragments awaiting review, newest first."""
    types = [source_type] if isinstance(source_type, str) else list(source_type or [])
    query = "SELECT * FROM fragments WHERE review_state = 'candidate' AND superseded_by IS NULL"
    params: list = []
    if types:
        query += f" AND source_type IN ({','.join('?' * len(types))})"
        params.extend(types)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    with get_ro_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        tags_map = _fetch_tags_map(conn, [row["id"] for row in rows])
    return [_row_to_fragment(row, tags_map.get(row["id"], []), []) for row in rows]
