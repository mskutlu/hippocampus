"""Near-duplicate fragment detection.

For a personal-scale corpus (<10k fragments) a pairwise O(n²) cosine scan
finishes in well under a second. Pairs above the configured threshold are
candidates for merging via `hippo dedup --merge a b`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hippocampus import config, embeddings
from hippocampus.embeddings import search as semantic_search
from hippocampus.embeddings import store as vstore
from hippocampus.services import memory as memory_svc
from hippocampus.storage import fragments as frag_store


@dataclass
class DuplicatePair:
    keeper: str          # higher-confidence fragment id
    loser: str           # lower-confidence fragment id
    score: float         # cosine similarity in [0, 1]


def _make_pair(frag_a: frag_store.Fragment, frag_b: frag_store.Fragment, score: float) -> DuplicatePair:
    if frag_a.confidence >= frag_b.confidence:
        return DuplicatePair(keeper=frag_a.id, loser=frag_b.id, score=score)
    return DuplicatePair(keeper=frag_b.id, loser=frag_a.id, score=score)


def _scan_pairs(
    min_score: float,
    max_score: float | None = None,
    limit: int | None = None,
) -> list[tuple[frag_store.Fragment, frag_store.Fragment, float]]:
    """Pairwise-scan stored embeddings per (model, project) in ``[min_score, max_score)``."""
    if max_score is not None and min_score >= max_score:
        return []
    if limit is not None and limit <= 0:
        return []

    # Hydrate live fragments once so we can resolve project and metadata in O(n)
    live = {f.id: f for f in frag_store.list_all(limit=10_000_000) if not f.superseded_by}
    provider = embeddings.load_provider()
    target_model = provider.model if provider is not None else None
    groups: dict[tuple[str, str | None, int], list[tuple[str, list[float]]]] = {}
    for fid, vec, model in vstore.iter_all(model=target_model):
        frag = live.get(fid)
        if frag is None or not vec:
            continue
        groups.setdefault((model, frag.project, len(vec)), []).append((fid, vec))

    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]

    matches: list[tuple[frag_store.Fragment, frag_store.Fragment, float]] = []
    for items in groups.values():
        if len(items) < 2:
            continue
        if np is not None:
            mat = np.asarray([vec for _, vec in items], dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            mat = mat / norms
            sim = mat @ mat.T
            mask = sim >= min_score
            if max_score is not None:
                mask = mask & (sim < max_score)
            ii, jj = np.where(np.triu(mask, k=1))
            for i, j in zip(ii.tolist(), jj.tolist()):
                matches.append((live[items[i][0]], live[items[j][0]], float(sim[i, j])))
        else:
            m = len(items)
            for i in range(m):
                fid_a, vec_a = items[i]
                for j in range(i + 1, m):
                    fid_b, vec_b = items[j]
                    score = semantic_search.cosine(vec_a, vec_b)
                    if score >= min_score and (max_score is None or score < max_score):
                        matches.append((live[fid_a], live[fid_b], score))

    matches.sort(key=lambda t: -t[2])
    if limit is not None and limit > 0:
        matches = matches[:limit]
    return matches


def find_duplicates(*, threshold: float | None = None, limit: int | None = None) -> list[DuplicatePair]:
    """Pairwise-scan stored embeddings per (model, project) and return pairs above threshold."""
    thr = float(threshold if threshold is not None else config.get_setting("dedup_cosine_threshold") or 0.95)
    return [_make_pair(fa, fb, score) for fa, fb, score in _scan_pairs(thr, limit=limit)]


def find_contradiction_candidates(
    *,
    low: float = 0.80,
    high: float = 0.95,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return same-project live fragment pairs with cosine similarity in ``[low, high)``."""
    return [
        {
            "fragment_a": fa.id,
            "fragment_b": fb.id,
            "summary_a": fa.summary,
            "summary_b": fb.summary,
            "project": fa.project,
            "score": round(score, 4),
        }
        for fa, fb, score in _scan_pairs(min_score=low, max_score=high, limit=limit)
    ]


def merge(keeper_id: str, loser_id: str) -> dict | None:
    """Merge `loser_id` into `keeper_id` and supersede the loser.

    Returns a summary dict, or None if either is missing. A pair that cannot
    be merged yields {"merged": False, "reason": ...}.
    """
    keeper = frag_store.get(keeper_id)
    loser = frag_store.get(loser_id)
    if keeper is None or loser is None:
        return None
    if keeper_id == loser_id:
        return {"merged": False, "reason": "cannot merge a fragment into itself"}
    if keeper.superseded_by:
        return {"merged": False, "reason": f"{keeper_id} is itself superseded by {keeper.superseded_by}"}
    try:
        memory_svc.check_supersedable(loser_id, keeper.project)
    except ValueError as e:
        return {"merged": False, "reason": str(e)}

    # Copy loser's tags to keeper (canonicalization handled in update_fields)
    add_tags = [t for t in (loser.tags or []) if t not in (keeper.tags or [])]
    # Append loser content if it's not already a substring of the keeper
    new_content = keeper.content or ""
    loser_content = (loser.content or "").strip()
    if loser_content and loser_content.lower() not in new_content.lower():
        new_content = f"{new_content}\n\n---\n[merged from {loser_id}]\n{loser_content}".strip()

    new_conf = max(keeper.confidence, loser.confidence)
    new_accessed = (keeper.accessed or 0) + (loser.accessed or 0)
    pinned = keeper.pinned or loser.pinned

    frag_store.update_fields(
        keeper_id,
        content=new_content,
        confidence=new_conf,
        pinned=pinned,
        add_tags=add_tags,
    )
    # Override accessed counter directly — update_fields supports `accessed_delta`,
    # so we apply the delta needed to reach the merged total.
    delta = new_accessed - (keeper.accessed or 0)
    if delta > 0:
        frag_store.update_fields(keeper_id, accessed_delta=int(delta))

    memory_svc.link_supersede(loser_id, keeper_id)

    # Best-effort: re-embed the keeper with merged content; remove loser
    try:
        semantic_search.upsert_for_fragment(keeper_id)
    except Exception:
        pass
    try:
        vstore.delete(loser_id)
    except Exception:
        pass

    return {
        "merged": True,
        "keeper": keeper_id,
        "loser": loser_id,
        "new_confidence": new_conf,
        "added_tags": add_tags,
    }
