"""Access-boost dynamics.

On any `recall` or `get_fragment` call:

* confidence += BOOST_DELTA * (1 - confidence)   (asymptotic, V11)
* fragments already injected into the session are not boosted (V11)
* accessed   += 1
* last_accessed_at = now
* optional context_tag is recorded in feedback_log (never as a tag)
* session_accesses is logged
* pairwise associations are strengthened across all co-returned ids
* below_threshold_since is cleared (shield against auto-archive)
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Sequence

from hippocampus import config
from hippocampus.dynamics import outcomes
from hippocampus.storage import associations, feedback, fragments as frag_store, sessions


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def boost_delta(confidence: float) -> float:
    """Asymptotic boost: large when unsure, vanishing near 1.0."""
    return config.BOOST_DELTA * max(0.0, 1.0 - confidence)


def record_access(
    fragment_id: str,
    *,
    session_id: str | None,
    confidence: float | None = None,
    via: str = "recall",
) -> frag_store.Fragment | None:
    """Count an access and shield the fragment from auto-archive."""
    updated = frag_store.update_fields(
        fragment_id,
        confidence=confidence,
        accessed_delta=1,
        last_accessed_at=_utc_now(),
        below_threshold_since=None,  # clear any pending-archive flag
    )
    if session_id:
        sessions.log_access(session_id, fragment_id, via=via)
    return updated


def boost(
    fragment_id: str,
    *,
    context_tag: str | None = None,
    session_id: str | None = None,
    client: str | None = None,
    via: str = "recall",
) -> frag_store.Fragment | None:
    """Apply access boost to a single fragment. Returns the updated fragment."""
    current = frag_store.get(fragment_id)
    if current is None:
        return None

    if session_id is None and client:
        session_id = sessions.current_session_id(client, open_if_missing=True)
    if outcomes.evidence_mode():
        updated = record_access(fragment_id, session_id=session_id, via=via)
        feedback.log(fragment_id, "access", delta=0.0, reason=context_tag, session_id=session_id)
        return updated

    if session_id and fragment_id in sessions.injected_fragment_ids(session_id):
        return current

    delta = boost_delta(current.confidence)
    new_conf = min(config.CONFIDENCE_MAX, current.confidence + delta)

    updated = record_access(fragment_id, session_id=session_id, confidence=new_conf, via=via)

    feedback.log(
        fragment_id,
        "boost",
        delta=delta,
        reason=context_tag,
        session_id=session_id,
    )

    # v1.6.0 — zombie protection: auto-pin once a fragment has been accessed
    # enough times that decay has clearly proven useless. Pinning halts decay
    # so the knowledge stops disappearing despite being in active use.
    if (
        updated is not None
        and not updated.pinned
        and updated.review_state == "approved"
        and not updated.superseded_by
    ):
        threshold = int(config.get_setting("auto_pin_access_threshold") or 0)
        if threshold > 0 and updated.accessed >= threshold:
            updated = frag_store.update_fields(fragment_id, pinned=True) or updated
            feedback.log(
                fragment_id,
                "auto-pin",
                reason="access-threshold",
                session_id=session_id,
            )

    return updated


def boost_many(
    fragment_ids: Sequence[str],
    *,
    context_tag: str | None = None,
    session_id: str | None = None,
    client: str | None = None,
    cluster_propagate: bool = False,
    via: str = "recall",
) -> list[frag_store.Fragment]:
    """Boost every fragment in the list + strengthen all pairwise associations.

    If `cluster_propagate=True`, also apply a smaller boost to each fragment's
    first-degree neighbors via the associations graph (v1.6.0 C2). The neighbor
    boost is `BOOST_DELTA * cluster_boost_factor` (default 0.33×).
    """
    updated: list[frag_store.Fragment] = []
    for fid in fragment_ids:
        f = boost(fid, context_tag=context_tag, session_id=session_id, client=client, via=via)
        if f is not None:
            updated.append(f)
    if len(fragment_ids) > 1:
        associations.strengthen_all(fragment_ids)

    if cluster_propagate and updated and not outcomes.evidence_mode():
        factor = float(config.get_setting("cluster_boost_factor") or 0.0)
        if factor > 0.0:
            neighbor_delta = config.BOOST_DELTA * factor
            seen: set[str] = {f.id for f in updated}
            for f in updated:
                for nb_id in associations.neighbors_of(f.id):
                    if nb_id in seen:
                        continue
                    seen.add(nb_id)
                    _small_boost(
                        nb_id,
                        neighbor_delta,
                        context_tag=f"cluster:{f.id}",
                        session_id=session_id,
                    )
    return updated


def _small_boost(
    fragment_id: str,
    delta: float,
    *,
    context_tag: str | None = None,
    session_id: str | None = None,
) -> None:
    """Apply a custom-delta boost (used for cluster propagation, smaller than BOOST_DELTA)."""
    current = frag_store.get(fragment_id)
    if current is None:
        return
    actual_delta = delta * max(0.0, 1.0 - current.confidence)
    new_conf = min(config.CONFIDENCE_MAX, current.confidence + actual_delta)
    if new_conf == current.confidence:
        return
    below_flag: None | bool = None if new_conf >= config.ARCHIVE_THRESHOLD else False
    frag_store.update_fields(
        fragment_id,
        confidence=new_conf,
        below_threshold_since=below_flag,
    )
    feedback.log(
        fragment_id,
        "boost",
        delta=actual_delta,
        reason=context_tag,
        session_id=session_id,
    )


def mark_useful(fragment_id: str, session_id: str | None = None) -> frag_store.Fragment | None:
    """Explicit positive feedback: the only way past the asymptote to 1.0."""
    current = frag_store.get(fragment_id)
    if current is None:
        return None
    if outcomes.shadow_mode():
        outcomes.shadow_apply(session_id, fragment_id, "helped", "strong", "mark_useful")
    if outcomes.evidence_mode():
        delta = outcomes.apply(session_id, fragment_id, "helped", "strong", "mark_useful")
        if delta is not None:
            feedback.log(fragment_id, "useful", delta=delta, session_id=session_id)
        return frag_store.get(fragment_id)
    updated = frag_store.update_fields(
        fragment_id,
        confidence=config.CONFIDENCE_MAX,
        accessed_delta=1,
        last_accessed_at=_utc_now(),
        below_threshold_since=None,
    )
    feedback.log(
        fragment_id,
        "useful",
        delta=config.CONFIDENCE_MAX - current.confidence,
        session_id=session_id,
    )
    return updated


def apply_negative_feedback(
    fragment_id: str,
    reason: str | None = None,
    session_id: str | None = None,
) -> frag_store.Fragment | None:
    """`forget(id)` — apply -FEEDBACK_DELTA and log it."""
    current = frag_store.get(fragment_id)
    if current is None:
        return None
    if outcomes.shadow_mode() and reason != "user_negation_inferred":
        outcomes.shadow_apply(session_id, fragment_id, "hurt", "strong", "explicit")
    if outcomes.evidence_mode():
        delta = outcomes.apply(session_id, fragment_id, "hurt", "strong", "explicit")
        if delta is not None:
            feedback.log(fragment_id, "negative", delta=delta, reason=reason, session_id=session_id)
        return frag_store.get(fragment_id)
    new_conf = max(config.CONFIDENCE_MIN, current.confidence - config.FEEDBACK_DELTA)
    below_flag: str | bool = (
        _utc_now()
        if new_conf < config.ARCHIVE_THRESHOLD and current.below_threshold_since is None
        else False
    )
    updated = frag_store.update_fields(
        fragment_id,
        confidence=new_conf,
        below_threshold_since=below_flag,
    )
    feedback.log(
        fragment_id,
        "negative",
        delta=-config.FEEDBACK_DELTA,
        reason=reason,
        session_id=session_id,
    )
    return updated
