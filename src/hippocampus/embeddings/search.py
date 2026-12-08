"""Cosine-similarity search + upsert helpers.

Ranking uses one numpy matrix multiply over a normalized, in-process cached
matrix (numpy ships with every embedding provider). The pure-Python path is
kept only as a fallback when numpy is unavailable.
"""

from __future__ import annotations

import logging
import math
from typing import Iterable

from hippocampus import config
from hippocampus.embeddings import load_provider, store as vstore
from hippocampus.storage import fragments as frag_store

log = logging.getLogger("hippocampus.embeddings.search")


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _norm(v: list[float]) -> float:
    return math.sqrt(sum(x * x for x in v))


def cosine(a: list[float], b: list[float]) -> float:
    na, nb = _norm(a), _norm(b)
    if na == 0 or nb == 0:
        return 0.0
    return _dot(a, b) / (na * nb)


def _text_for_fragment(frag) -> str:
    """The text we embed for a fragment: summary followed by content."""
    summary = (frag.summary or "").strip()
    content = (frag.content or "").strip()
    if summary and content and summary.lower() not in content.lower():
        return f"{summary}\n\n{content}"
    return content or summary


def upsert_for_fragment(fragment_id: str) -> bool:
    """Embed one fragment and store its vector. Returns True on success.

    Never raises: returns False on any error (logged to stderr).
    """
    provider = load_provider()
    if provider is None:
        return False
    frag = frag_store.get(fragment_id)
    if frag is None:
        return False
    text = _text_for_fragment(frag)
    if not text:
        return False
    try:
        vectors = provider.embed([text])
        vstore.put(fragment_id, vectors[0], model=provider.model)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("embedding failed for fragment %s: %s", fragment_id, e)
        return False


def _fetch_texts_for_ids(chunk_ids: list[str]) -> list[tuple[str, str]]:
    """Batch-fetch (fragment_id, text_to_embed) preserving `chunk_ids` order."""
    from types import SimpleNamespace

    from hippocampus.storage.db import get_ro_conn

    if not chunk_ids:
        return []
    texts_by_id: dict[str, str] = {}
    with get_ro_conn() as conn:
        for i in range(0, len(chunk_ids), 900):
            sub = chunk_ids[i : i + 900]
            placeholders = ",".join("?" * len(sub))
            for r in conn.execute(
                f"SELECT id, summary, content FROM fragments WHERE id IN ({placeholders})",
                sub,
            ).fetchall():
                text = _text_for_fragment(SimpleNamespace(summary=r["summary"], content=r["content"]))
                if text:
                    texts_by_id[r["id"]] = text
    return [(fid, texts_by_id[fid]) for fid in chunk_ids if fid in texts_by_id]


def reindex(force: bool = False, batch: int = 64) -> dict:
    """Embed missing (or all if force) fragments. Returns a stats dict."""
    provider = load_provider()
    if provider is None:
        return {"status": "unavailable", "reason": "provider_not_loaded"}

    model = provider.model
    target_ids: list[str] = (
        [f.id for f in frag_store.list_all(limit=10_000_000)]
        if force
        else vstore.missing_ids(model=model)
    )
    total = len(target_ids)
    embedded = 0
    errors = 0

    for i in range(0, total, batch):
        chunk_ids = target_ids[i : i + batch]
        pairs = _fetch_texts_for_ids(chunk_ids)
        if not pairs:
            continue
        try:
            vectors = provider.embed([t for _, t in pairs])
        except Exception as e:  # noqa: BLE001
            log.warning("batch embed failed: %s", e)
            errors += len(pairs)
            continue
        items = [(fid, vec, model) for (fid, _), vec in zip(pairs, vectors)]
        try:
            vstore.put_many(items)
            embedded += len(items)
        except Exception as e:  # noqa: BLE001
            log.warning("batch store failed: %s", e)
            errors += len(items)

    return {
        "status": "ok",
        "total_fragments_targeted": total,
        "embedded": embedded,
        "errors": errors,
        "model": model,
        "dim": provider.dim,
    }


_MATRIX_CACHE: dict[
    tuple[str, str],
    tuple[tuple[int, str, int, int], list[str], "object"],
] = {}


def _matrix_for(model: str):
    """(ids, normalized float32 matrix) for `model`, cached per (DB_PATH, model).

    The cache signature combines (row count, newest created_at, total byte
    length, PRAGMA data_version) so both in-process and external writes
    invalidate stale matrices.
    """
    import numpy as np

    from hippocampus.storage.db import get_ro_conn

    cache_key = (str(config.DB_PATH), model)
    with get_ro_conn() as conn:
        sig_row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(created_at), '') AS t, "
            "COALESCE(SUM(LENGTH(vector)), 0) AS bytes "
            "FROM fragment_embeddings WHERE model = ?",
            (model,),
        ).fetchone()
        data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
        sig = (
            int(sig_row["n"]),
            str(sig_row["t"]),
            int(sig_row["bytes"]),
            data_version,
        )
        cached = _MATRIX_CACHE.get(cache_key)
        if cached and cached[0] == sig:
            return cached[1], cached[2]
        rows = conn.execute(
            "SELECT fragment_id, vector, dim FROM fragment_embeddings WHERE model = ?", (model,)
        ).fetchall()
    if not rows:
        _MATRIX_CACHE[cache_key] = (sig, [], None)
        return [], None
    dim = int(rows[0]["dim"])
    ids = [r["fragment_id"] for r in rows if int(r["dim"]) == dim]
    buf = b"".join(bytes(r["vector"]) for r in rows if int(r["dim"]) == dim)
    mat = np.frombuffer(buf, dtype=np.float32).reshape(len(ids), dim).astype(np.float32, copy=True)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    mat /= norms
    _MATRIX_CACHE[cache_key] = (sig, ids, mat)
    return ids, mat


def _topk_numpy(q_vec: list[float], model: str, k: int, allowed_ids: set[str] | None) -> list[tuple[str, float]]:
    import numpy as np

    ids, mat = _matrix_for(model)
    if mat is None or not ids:
        return []
    q = np.asarray(q_vec, dtype=np.float32)
    qn = float(np.linalg.norm(q))
    if qn == 0:
        return []
    scores = mat @ (q / qn)
    if allowed_ids is not None:
        mask = np.fromiter((fid in allowed_ids for fid in ids), dtype=bool, count=len(ids))
        scores = np.where(mask, scores, -np.inf)
    n = min(k, len(ids))
    if n <= 0:
        return []
    top = np.argpartition(-scores, n - 1)[:n]
    top = top[np.argsort(-scores[top])]
    return [(ids[i], float(scores[i])) for i in top if np.isfinite(scores[i])]


def semantic_topk(
    query: str,
    k: int = 5,
    *,
    allowed_ids: set[str] | None = None,
) -> list[tuple[str, float]]:
    """Return [(fragment_id, cosine_score)] for top-k semantic matches.

    `allowed_ids` restricts candidates before ranking (project scope, V11) so
    hidden fragments never consume the k slots. Empty list if embeddings
    aren't loaded or the provider is unavailable.
    """
    provider = load_provider()
    if provider is None:
        return []
    if vstore.count() == 0:
        return []
    try:
        q_vec = provider.embed([query])[0]
    except Exception as e:  # noqa: BLE001
        log.warning("query embed failed: %s", e)
        return []

    try:
        return _topk_numpy(q_vec, provider.model, k, allowed_ids)
    except ImportError:
        pass

    results: list[tuple[str, float]] = []
    for fid, vec, _ in vstore.iter_all(model=provider.model):
        if allowed_ids is not None and fid not in allowed_ids:
            continue
        results.append((fid, cosine(q_vec, vec)))
    results.sort(key=lambda t: -t[1])
    return results[:k]


def stats() -> dict:
    provider = load_provider()
    embedded = vstore.count()
    total = frag_store.count()
    configured_weight = config.get_setting("semantic_weight")
    return {
        "embedded": embedded,
        "total_fragments": total,
        "coverage": round(embedded / total, 4) if total else 0.0,
        "model": provider.model if provider else None,
        "dim": provider.dim if provider else None,
        "provider_available": provider is not None,
        "semantic_weight": 0.5 if configured_weight is None else configured_weight,
    }
