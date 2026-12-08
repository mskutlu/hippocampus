"""Near-duplicate fragment detection.

For a personal-scale corpus (<10k fragments) a pairwise O(n²) cosine scan
finishes in well under a second. Pairs above the configured threshold are
candidates for merging via `hippo dedup --merge a b`.
"""

from __future__ import annotations

from dataclasses import dataclass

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


def _make_pair(fid_a: str, fid_b: str, score: float, live: dict[str, frag_store.Fragment]) -> DuplicatePair:
    if live[fid_a].confidence >= live[fid_b].confidence:
        return DuplicatePair(keeper=fid_a, loser=fid_b, score=score)
    return DuplicatePair(keeper=fid_b, loser=fid_a, score=score)


def find_duplicates(*, threshold: float | None = None, limit: int | None = None) -> list[DuplicatePair]:
    """Pairwise-scan stored embeddings per (model, project) and return pairs above threshold."""
    thr = float(threshold if threshold is not None else config.get_setting("dedup_cosine_threshold") or 0.95)

    pairs: list[DuplicatePair] = []
    # Hydrate live fragments once so we can pick keepers in O(n)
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

    for items in groups.values():
        if len(items) < 2:
            continue
        if np is not None:
            mat = np.asarray([vec for _, vec in items], dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            mat = mat / norms
            sim = mat @ mat.T
            ii, jj = np.where(np.triu(sim >= thr, k=1))
            for i, j in zip(ii.tolist(), jj.tolist()):
                pairs.append(_make_pair(items[i][0], items[j][0], float(sim[i, j]), live))
        else:
            m = len(items)
            for i in range(m):
                fid_a, vec_a = items[i]
                for j in range(i + 1, m):
                    fid_b, vec_b = items[j]
                    score = semantic_search.cosine(vec_a, vec_b)
                    if score >= thr:
                        pairs.append(_make_pair(fid_a, fid_b, score, live))

    pairs.sort(key=lambda p: -p.score)
    if limit and limit > 0:
        pairs = pairs[:limit]
    return pairs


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
