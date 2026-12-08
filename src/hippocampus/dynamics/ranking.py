"""Ranking for injection.

Each fragment is scored with
    score = confidence * RANK_W_CONFIDENCE + recency * RANK_W_RECENCY
where
    recency = exp(-days_since_last_access / RECENCY_HALFLIFE_DAYS)

The top-N list is produced without touching confidence (no boost on ranking).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from hippocampus import config
from hippocampus.storage import fragments as frag_store
from hippocampus.storage.db import get_ro_conn


def _parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def recency_factor(last_accessed_at: str | None, now: datetime | None = None) -> float:
    """Return recency weight in [0, 1]. 1 = just accessed, →0 = long ago."""
    now = now or datetime.now(timezone.utc)
    dt = _parse_utc(last_accessed_at)
    if dt is None:
        # Never accessed → treat recency as 0.
        return 0.0
    days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return math.exp(-days / config.RECENCY_HALFLIFE_DAYS)


def compute_score(confidence: float, last_accessed_at: str | None, now: datetime | None = None) -> float:
    r = recency_factor(last_accessed_at, now)
    return confidence * config.RANK_W_CONFIDENCE + r * config.RANK_W_RECENCY


def ranked_score(frag: frag_store.Fragment, now: datetime | None = None) -> float:
    score = compute_score(frag.confidence, frag.last_accessed_at, now)
    if frag.pinned:
        score += float(config.get_setting("pin_rank_bonus") or 0.0)
    return min(1.0, score)


def _fetch_recent_missing(
    seen_ids: set[str],
    min_confidence: float,
    limit: int,
    project: str | None,
    scope: str,
) -> list[frag_store.Fragment]:
    """Fetch recently accessed eligible fragments in scope not already in `seen_ids`."""
    clause, extra = frag_store.scope_clause(project, scope, alias="")
    query = (
        "SELECT * FROM fragments WHERE confidence >= ? "
        "AND review_state = 'approved' AND superseded_by IS NULL"
        f"{clause} ORDER BY last_accessed_at DESC, confidence DESC LIMIT ?"
    )
    params: list = [min_confidence, *extra, limit]
    with get_ro_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        missing_rows = [r for r in rows if r["id"] not in seen_ids]
        if not missing_rows:
            return []
        missing_ids = [r["id"] for r in missing_rows]
        tags_by_id: dict[str, list[str]] = {}
        for i in range(0, len(missing_ids), 900):
            chunk = missing_ids[i : i + 900]
            placeholders = ",".join("?" * len(chunk))
            for tr in conn.execute(
                f"SELECT fragment_id, tag FROM fragment_tags WHERE fragment_id IN ({placeholders}) ORDER BY tag",
                chunk,
            ).fetchall():
                tags_by_id.setdefault(tr["fragment_id"], []).append(tr["tag"])
        return [
            frag_store._row_to_fragment(r, tags_by_id.get(r["id"], []), [])
            for r in missing_rows
        ]


def top_n(
    limit: int | None = None,
    min_confidence: float = 0.0,
    *,
    project: str | None = None,
    scope: str = "all",
) -> list[frag_store.Fragment]:
    """Return highest-scoring fragments for injection. Review candidates and
    superseded fragments are never injected.

    scope='global' -> only project-less fragments (rules file block)
    scope='project' -> current project + global (hook payload)
    scope='all' -> everything (legacy behaviour)
    """
    n = limit if limit is not None else config.TOP_N_DEFAULT
    now = datetime.now(timezone.utc)
    pool_limit = max(200, n * 4)

    # Fetch top-confidence and most-recently-accessed candidates so recent
    # moderate-confidence memories are never crowded out of the scoring pool.
    pool = frag_store.list_all(
        min_confidence=min_confidence, limit=pool_limit, project=project, scope=scope,
        eligible_only=True,
    )
    by_id: dict[str, frag_store.Fragment] = {f.id: f for f in pool}
    for f in _fetch_recent_missing(set(by_id), min_confidence, pool_limit, project, scope):
        by_id.setdefault(f.id, f)
    scored = [(ranked_score(f, now), f) for f in by_id.values()]

    # Stable two-pass sort: newest access breaks score ties (V11), then score.
    scored.sort(key=lambda t: t[1].last_accessed_at or "", reverse=True)
    scored.sort(key=lambda t: (-t[0], not t[1].pinned))
    return [f for _, f in scored[:n]]
