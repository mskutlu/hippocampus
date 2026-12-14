"""Long-term memory MCP tools (recall, remember, supersede, feedback, listing)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from hippocampus import config
from hippocampus.dynamics import boost as boost_dyn, ranking
from hippocampus.mcp._common import (
    _as_dict,
    _client_name,
    _current_project,
    _ensure_bootstrapped,
)
from hippocampus.services import memory as memory_svc
from hippocampus.storage import associations, feedback, fragments as frag_store, sessions

_RRF_K = 60  # standard RRF constant
NEIGHBOR_CONTENT_CHARS = memory_svc.NEIGHBOR_CONTENT_CHARS

remember = memory_svc.remember
_similar_fragments = memory_svc.similar_fragments
_check_supersedable = memory_svc.check_supersedable
_link_supersede = memory_svc.link_supersede


def _rrf(rank: int | None) -> float:
    """Reciprocal-rank contribution for a 1-based rank; 0 when absent."""
    return 1.0 / (_RRF_K + rank) if rank else 0.0


def recall(
    query: str,
    limit: int = 5,
    min_confidence: float = 0.0,
    context_tag: str | None = None,
    boost: bool = True,
    scope: str = "project",
    include_candidates: bool = True,
) -> dict[str, Any]:
    """Hybrid FTS + semantic search. Every returned hit is boosted unless
    `boost=False` (used by hook injection, which is not a real access).

    Superseded fragments are never returned. `include_candidates=False`
    also drops fragments still awaiting review (hook injection).

    `scope='project'` (default) returns the current project's fragments plus
    global ones; `scope='all'` searches every project (V11).

    Candidates are fused with weighted Reciprocal Rank Fusion (RRF):
        final = (1 - semantic_weight) / (60 + fts_rank)
              + semantic_weight / (60 + semantic_rank)

    Rank-based fusion sidesteps the scale mismatch between FTS rank scores
    and raw cosine values. `semantic_weight` is a setting (default 0.5).
    When embeddings aren't available, we fall back to pure FTS. When FTS
    returns nothing, we fall back to pure semantic.
    """
    _ensure_bootstrapped()

    pool_size = max(limit * 4, limit + 3)
    scope = scope if scope in ("project", "all", "global") else "project"
    project = _current_project() if scope == "project" else None

    # --- FTS candidates -----------------------------------------------------
    # FTS5 has its own syntax (column:value, hyphens, quotes, parentheses, etc).
    # Free-text user queries can trip the parser; degrade to semantic-only on error.
    try:
        fts_hits = frag_store.search_fts(
            query=query, limit=pool_size, min_confidence=min_confidence, project=project, scope=scope
        )
    except Exception:
        # FTS parse error — fall back to semantic-only. Try a sanitised retry
        # first so we still get FTS hits for the common single-word case.
        import re as _re

        sanitised = _re.sub(r"[^\w\s]", " ", query).strip()
        try:
            fts_hits = (
                frag_store.search_fts(
                    query=sanitised, limit=pool_size, min_confidence=min_confidence, project=project, scope=scope
                )
                if sanitised
                else []
            )
        except Exception:
            fts_hits = []
    fts_ranks: dict[str, int] = {}
    fts_frags: dict[str, Any] = {}
    for rank_idx, f in enumerate(fts_hits):
        fts_ranks[f.id] = rank_idx + 1
        fts_frags[f.id] = f

    # --- Semantic candidates ------------------------------------------------
    semantic_ranks: dict[str, int] = {}
    semantic_scores: dict[str, float] = {}  # raw cosine, for diagnostics only
    semantic_available = False
    allowed_scope: set[str] | None = None
    allowed_scope_loaded = False
    try:
        from hippocampus.embeddings import search as semantic_search  # lazy

        allowed_scope = frag_store.ids_in_scope(project, scope)
        allowed_scope_loaded = True
        sem_hits = semantic_search.semantic_topk(
            query, k=pool_size, allowed_ids=allowed_scope
        )
        for rank_idx, (fid, score) in enumerate(sem_hits):
            semantic_ranks[fid] = rank_idx + 1
            semantic_scores[fid] = max(0.0, float(score))
        semantic_available = len(sem_hits) > 0
    except Exception:
        semantic_available = False

    if not fts_ranks and not semantic_ranks:
        return {
            "query": query,
            "count": 0,
            "fragments": [],
            "semantic_available": semantic_available,
            "semantic_weight": 0.0,
        }

    # --- Fuse (weighted RRF) --------------------------------------------------
    configured_weight = config.get_setting("semantic_weight")
    w_sem = float(0.5 if configured_weight is None else configured_weight)
    if not semantic_available:
        w_sem = 0.0
    if not fts_ranks:
        w_sem = 1.0
    w_fts = 1.0 - w_sem

    all_ids = set(fts_ranks) | set(semantic_ranks)
    ranked: list[tuple[str, float]] = []
    for fid in all_ids:
        combined = _rrf(fts_ranks.get(fid)) * w_fts + _rrf(semantic_ranks.get(fid)) * w_sem
        ranked.append((fid, combined))
    ranked.sort(key=lambda t: -t[1])

    # Hydrate the full ranked pool before slicing so candidate down-weighting
    # and 1-hop associative expansion can re-order or surface neighbors cleanly.
    penalty_raw = config.get_setting("recall_candidate_penalty")
    cand_penalty = 0.5 if penalty_raw is None else float(penalty_raw)
    graph_boost_raw = config.get_setting("recall_graph_boost")
    graph_boost = 0.15 if graph_boost_raw is None else float(graph_boost_raw)
    graph_hops_raw = config.get_setting("recall_graph_hops")
    graph_hops = 1 if graph_hops_raw is None else int(graph_hops_raw)

    hydrated: dict[str, frag_store.Fragment] = {}
    scores_map: dict[str, float] = {}
    for fid, combined in ranked:
        f = fts_frags.get(fid) or frag_store.get(fid)
        if f is None or f.confidence < min_confidence or f.superseded_by:
            continue
        if not include_candidates and f.review_state != "approved":
            continue
        score = combined * cand_penalty if f.review_state == "candidate" else combined
        hydrated[fid] = f
        scores_map[fid] = score

    if not hydrated:
        return {
            "query": query,
            "count": 0,
            "fragments": [],
            "semantic_available": semantic_available,
            "semantic_weight": round(w_sem, 2),
        }

    initial_sorted = sorted(hydrated.keys(), key=lambda fid: -scores_map[fid])
    approved_seeds = [fid for fid in initial_sorted if hydrated[fid].review_state == "approved"]
    if len(approved_seeds) >= 3:
        seed_ids = approved_seeds[:3]
    else:
        seed_ids = sorted(
            initial_sorted,
            key=lambda fid: (0 if hydrated[fid].review_state == "approved" else 1, -scores_map[fid]),
        )[:3]

    graph_boosts: dict[str, float] = {}
    if graph_hops >= 1 and graph_boost > 0.0 and seed_ids:
        if not allowed_scope_loaded:
            allowed_scope = frag_store.ids_in_scope(project, scope)
            allowed_scope_loaded = True
        for seed_rank, seed_id in enumerate(seed_ids, start=1):
            for nb_id, weight, _count in associations.get_associated(seed_id, limit=5):
                if weight < 2.0:
                    continue
                if allowed_scope is not None and nb_id not in allowed_scope:
                    continue
                nb = hydrated.get(nb_id) or frag_store.get(nb_id)
                if nb is None or nb.confidence < min_confidence or nb.superseded_by:
                    continue
                if not include_candidates and nb.review_state != "approved":
                    continue
                delta = graph_boost * _rrf(seed_rank) * min(1.0, float(weight) / 5.0)
                hydrated[nb_id] = nb
                scores_map[nb_id] = scores_map.get(nb_id, 0.0) + delta
                graph_boosts[nb_id] = graph_boosts.get(nb_id, 0.0) + delta

    final_ids = sorted(hydrated.keys(), key=lambda fid: -scores_map[fid])
    hit_frags = [hydrated[fid] for fid in final_ids[:limit]]
    if not hit_frags:
        return {
            "query": query,
            "count": 0,
            "fragments": [],
            "semantic_available": semantic_available,
            "semantic_weight": round(w_sem, 2),
        }

    # Boost all hits (biology) + associations
    hit_ids = [f.id for f in hit_frags]
    if boost:
        client = _client_name()
        session_id = sessions.current_session_id(client)
        boosted = boost_dyn.boost_many(
            hit_ids, context_tag=context_tag, session_id=session_id, client=client
        )
    else:
        boosted = hit_frags

    fragments_out: list[dict[str, Any]] = []
    for f in boosted:
        fragments_out.append(
            {
                "id": f.id,
                "summary": f.summary,
                "content": f.content,
                "confidence": round(f.confidence, 6),
                "accessed": f.accessed,
                "tags": f.tags,
                "pinned": f.pinned,
                "project": f.project,
                "source_ref": f.source_ref,
                "review_state": f.review_state,
                "associated_with": f.associated_with,
                "scores": {
                    "fts_rank": fts_ranks.get(f.id),
                    "semantic_rank": semantic_ranks.get(f.id),
                    "semantic": round(semantic_scores.get(f.id, 0.0), 4),
                    "graph_boost": round(graph_boosts.get(f.id, 0.0), 4),
                },
            }
        )

    return {
        "query": query,
        "count": len(fragments_out),
        "scope": scope,
        "project": project,
        "semantic_available": semantic_available,
        "semantic_weight": round(w_sem, 2),
        "fragments": fragments_out,
    }


def supersede(old_id: str, new_id: str) -> dict[str, Any]:
    """Mark `old_id` as replaced by the existing fragment `new_id`."""
    _ensure_bootstrapped()
    new = frag_store.get(new_id)
    if new is None:
        raise ValueError(f"replacement fragment not found: {new_id}")
    if new.id == old_id:
        raise ValueError("a fragment cannot supersede itself")
    if new.superseded_by:
        raise ValueError(f"{new_id} is itself superseded by {new.superseded_by}")
    _check_supersedable(old_id, new.project)
    return {"superseded": _as_dict(_link_supersede(old_id, new_id)), "replacement": _as_dict(new)}


def forget(fragment_id: str, reason: str | None = None) -> dict[str, Any]:
    """Apply negative feedback to a fragment."""
    _ensure_bootstrapped()
    updated = boost_dyn.apply_negative_feedback(fragment_id, reason=reason)
    if updated is None:
        return {"found": False, "fragment_id": fragment_id}
    return {"found": True, "fragment": _as_dict(updated)}


def pin(fragment_id: str) -> dict[str, Any]:
    """Pin and approve a fragment so it is shielded from decay."""
    _ensure_bootstrapped()
    updated = frag_store.update_fields(fragment_id, pinned=True, review_state="approved")
    if updated is None:
        return {"found": False, "fragment_id": fragment_id}
    feedback.log(fragment_id, "pin")
    return {"found": True, "fragment": _as_dict(updated)}


def unpin(fragment_id: str) -> dict[str, Any]:
    """Remove the pin shield from a fragment."""
    _ensure_bootstrapped()
    updated = frag_store.update_fields(fragment_id, pinned=False)
    if updated is None:
        return {"found": False, "fragment_id": fragment_id}
    feedback.log(fragment_id, "unpin")
    return {"found": True, "fragment": _as_dict(updated)}


def mark(fragment_id: str, useful: bool, reason: str | None = None) -> dict[str, Any]:
    """Explicit feedback. useful=True sets confidence to 1.0; False applies the negative delta."""
    _ensure_bootstrapped()
    client = _client_name()
    session_id = sessions.current_session_id(client)
    if useful:
        updated = boost_dyn.mark_useful(fragment_id, session_id=session_id)
    else:
        updated = boost_dyn.apply_negative_feedback(
            fragment_id, reason=reason or "not-useful", session_id=session_id
        )
    if updated is None:
        return {"found": False, "fragment_id": fragment_id}
    return {"found": True, "useful": useful, "fragment": _as_dict(updated)}


def get_fragment(fragment_id: str, boost_on_read: bool = True) -> dict[str, Any]:
    """Fetch a single fragment by id, optionally boosting its confidence."""
    _ensure_bootstrapped()
    if boost_on_read:
        client = _client_name()
        session_id = sessions.current_session_id(client)
        updated = boost_dyn.boost(fragment_id, session_id=session_id, client=client)
        if updated is None:
            return {"found": False, "fragment_id": fragment_id}
        return {"found": True, "fragment": _as_dict(updated)}

    frag = frag_store.get(fragment_id)
    if frag is None:
        return {"found": False, "fragment_id": fragment_id}
    return {"found": True, "fragment": _as_dict(frag)}


def list_fragments(
    tag: str | None = None,
    min_confidence: float = 0.0,
    limit: int = 20,
    project: str | None = None,
    scope: str = "all",
) -> dict[str, Any]:
    """List fragments filtered by tag, minimum confidence, and scope without boosting."""
    _ensure_bootstrapped()
    if scope == "project" and project is None:
        project = _current_project()
    items = (
        frag_store.list_by_tag(tag, limit=limit)
        if tag
        else frag_store.list_all(min_confidence=min_confidence, limit=limit, project=project, scope=scope)
    )
    if tag and scope != "all":
        allowed = frag_store.ids_in_scope(project, scope) or set()
        items = [f for f in items if f.id in allowed]
    return {"count": len(items), "fragments": [_as_dict(f) for f in items]}


def top_fragments(
    limit: int | None = None, project: str | None = None, scope: str = "all"
) -> dict[str, Any]:
    """Return top-ranked fragments by confidence and recency."""
    _ensure_bootstrapped()
    if scope == "project" and project is None:
        project = _current_project()
    items = ranking.top_n(limit=limit, project=project, scope=scope)
    return {
        "count": len(items),
        "project": project,
        "scope": scope,
        "fragments": [_as_dict(f) for f in items],
    }


def get_stats() -> dict[str, Any]:
    """Return high-level fragment, feedback, and configuration statistics."""
    _ensure_bootstrapped()
    total = frag_store.count()
    all_frags = frag_store.list_all(min_confidence=0.0, limit=10_000)
    pinned = sum(1 for f in all_frags if f.pinned)
    avg_confidence = sum(f.confidence for f in all_frags) / len(all_frags) if all_frags else 0.0
    recent_feedback = feedback.recent(limit=10)
    return {
        "total_fragments": total,
        "pinned_fragments": pinned,
        "average_confidence": round(avg_confidence, 6),
        "recent_feedback": recent_feedback,
        "hook_injection": sessions.injection_stats(),
        "archive_threshold": config.ARCHIVE_THRESHOLD,
        "boost_delta": config.BOOST_DELTA,
        "decay_delta": config.DECAY_DELTA,
        "feedback_delta": config.FEEDBACK_DELTA,
        "current_time_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
