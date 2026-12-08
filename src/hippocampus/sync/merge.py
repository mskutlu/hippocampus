"""Pure merge rules for device sync (V11). No I/O; shared by client tests.

A fragment record is a plain dict with the `fragments` columns plus
`tags` (list[str]). `updated_at` is the content timestamp (bumped only by
content/summary/pinned/project/tag changes, not by boosts), so "newer
updated_at wins" is a real edit-ordering rule. Tags follow the same rule:
when `updated_at` strictly differs, the newer edit's tags win (so tag deletions
propagate); when `updated_at` ties, tags are unioned. Dynamics fields merge
monotonically: accessed/confidence/last_accessed_at take the max.

Records from peers that predate the review gate carry no `review_state` /
`superseded_by`; the other side's value is kept, else a default is derived.
A candidate is never pinned: a pin from such a peer carries no evidence
that a human made it (same rule as migration 014).
"""

from __future__ import annotations

from typing import Any

from hippocampus.config import ARCHIVE_THRESHOLD
from hippocampus.dynamics.outcomes import compress
from hippocampus.storage.fragments import default_review_state

CONTENT_FIELDS = (
    "content", "summary", "source_type", "source_ref", "pinned", "project", "review_state", "superseded_by",
)


def _ts(value: str | None) -> str:
    return value or ""


def _with_review_defaults(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("review_state") not in ("candidate", "approved"):
        record["review_state"] = default_review_state(record.get("source_type"))
    if record["review_state"] == "candidate":
        record["pinned"] = 0
    record.setdefault("superseded_by", None)
    return record


def _remote_for_model(remote: dict[str, Any], rebase_compress: float | None) -> dict[str, Any]:
    """Old peers carry access-model confidence; compress it when we run evidence."""
    if rebase_compress is None or "evidence_at" in remote:
        return remote
    return {**remote, "confidence": compress(float(remote.get("confidence") or 0.0), rebase_compress)}


def _merge_confidence(local: dict[str, Any], remote: dict[str, Any]) -> float:
    lc, rc = float(local.get("confidence") or 0.0), float(remote.get("confidence") or 0.0)
    if "evidence_at" not in local or "evidence_at" not in remote:
        return max(lc, rc)
    le, re_ = _ts(local.get("evidence_at")), _ts(remote.get("evidence_at"))
    if le and re_:
        return rc if re_ > le else lc
    if le or re_:
        return lc if le else rc
    return max(lc, rc)


def merge_fragment(
    local: dict[str, Any] | None,
    remote: dict[str, Any],
    rebase_compress: float | None = None,
) -> dict[str, Any]:
    """Return the row to store. With no local copy the remote wins outright.

    `rebase_compress` is set only under the evidence model.
    """
    remote = _remote_for_model(remote, rebase_compress)
    if local is None:
        out = dict(remote)
        out["tags"] = sorted(set(remote.get("tags") or []))
        return _with_review_defaults(out)

    local_ts = _ts(local.get("updated_at"))
    remote_ts = _ts(remote.get("updated_at"))
    remote_newer = remote_ts > local_ts
    base, other = (remote, local) if remote_newer else (local, remote)
    out = {k: base[k] if k in base else other.get(k) for k in CONTENT_FIELDS}
    out["id"] = local["id"]
    out["updated_at"] = max(local_ts, remote_ts) or None
    out["created_at"] = min(
        [t for t in (_ts(local.get("created_at")), _ts(remote.get("created_at"))) if t] or [""]
    ) or None
    out["accessed"] = max(int(local.get("accessed") or 0), int(remote.get("accessed") or 0))
    out["confidence"] = _merge_confidence(local, remote)
    if "evidence_at" in local or "evidence_at" in remote:
        out["evidence_at"] = max(_ts(local.get("evidence_at")), _ts(remote.get("evidence_at"))) or None
        for key in ("helped_count", "hurt_count"):
            out[key] = max(int(local.get(key) or 0), int(remote.get(key) or 0))
    out["last_accessed_at"] = max(_ts(local.get("last_accessed_at")), _ts(remote.get("last_accessed_at"))) or None
    if out["confidence"] >= ARCHIVE_THRESHOLD:
        out["below_threshold_since"] = None
    else:
        flags = [t for t in (local.get("below_threshold_since"), remote.get("below_threshold_since")) if t]
        out["below_threshold_since"] = min(flags) if flags else None
    if remote_ts != local_ts:
        tags_raw = base["tags"] if "tags" in base else other.get("tags")
        out["tags"] = sorted(set(tags_raw or []))
    else:
        out["tags"] = sorted(set(local.get("tags") or []) | set(remote.get("tags") or []))
    return _with_review_defaults(out)


def changed(local: dict[str, Any] | None, merged: dict[str, Any]) -> bool:
    if local is None:
        return True
    keys = (*CONTENT_FIELDS, "updated_at", "accessed", "confidence", "last_accessed_at", "below_threshold_since",
            "evidence_at", "helped_count", "hurt_count")
    if any(local.get(k) != merged.get(k) for k in keys):
        return True
    return sorted(set(local.get("tags") or [])) != merged.get("tags")


def tombstone_wins(local: dict[str, Any] | None, deleted_at: str) -> bool:
    """A delete beats a local copy unless the copy was edited after the delete."""
    if local is None:
        return False
    return _ts(deleted_at) >= _ts(local.get("updated_at"))


def merge_association(local: dict[str, Any] | None, remote: dict[str, Any]) -> dict[str, Any]:
    if local is None:
        return dict(remote)
    return {
        "fragment_a": local["fragment_a"],
        "fragment_b": local["fragment_b"],
        "weight": max(float(local.get("weight") or 0.0), float(remote.get("weight") or 0.0)),
        "co_accessed_count": max(int(local.get("co_accessed_count") or 0), int(remote.get("co_accessed_count") or 0)),
        "last_co_accessed_at": max(_ts(local.get("last_co_accessed_at")), _ts(remote.get("last_co_accessed_at"))) or None,
    }
