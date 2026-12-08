"""V11 Phase 3 — pure merge rules."""

from __future__ import annotations

from hippocampus.sync import merge


def _frag(**kw):
    base = {
        "id": "frag_a", "content": "c", "summary": "s", "source_type": "manual", "source_ref": None,
        "confidence": 0.5, "accessed": 0, "last_accessed_at": None, "created_at": "2026-01-01T00:00:00.000Z",
        "updated_at": "2026-01-01T00:00:00.000Z", "pinned": 0, "below_threshold_since": None, "project": None,
        "review_state": "approved", "superseded_by": None, "tags": [],
    }
    base.update(kw)
    return base


def test_no_local_takes_remote():
    r = _frag(tags=["b", "a", "a"])
    out = merge.merge_fragment(None, r)
    assert out["content"] == "c" and out["tags"] == ["a", "b"]
    assert merge.changed(None, out)


def test_newer_content_wins_and_dynamics_take_max():
    local = _frag(content="old", updated_at="2026-01-02T00:00:00.000Z", accessed=10, confidence=0.9,
                  last_accessed_at="2026-01-05T00:00:00.000Z", pinned=1)
    remote = _frag(content="new", updated_at="2026-01-03T00:00:00.000Z", accessed=3, confidence=0.6,
                   last_accessed_at="2026-01-02T00:00:00.000Z", pinned=0, project="acme")
    out = merge.merge_fragment(local, remote)
    assert out["content"] == "new" and out["project"] == "acme"
    assert out["pinned"] == 0  # the newer edit carries the pin decision (an unpin)
    assert out["accessed"] == 10 and out["confidence"] == 0.9
    assert out["last_accessed_at"] == "2026-01-05T00:00:00.000Z"
    assert out["updated_at"] == "2026-01-03T00:00:00.000Z"


def test_older_remote_only_contributes_dynamics():
    local = _frag(content="mine", updated_at="2026-01-05T00:00:00.000Z", accessed=1, tags=["x"])
    remote = _frag(content="theirs", updated_at="2026-01-01T00:00:00.000Z", accessed=7, tags=["y"])
    out = merge.merge_fragment(local, remote)
    assert out["content"] == "mine" and out["accessed"] == 7 and out["tags"] == ["x"]


def test_tags_union_on_tie_and_lww_on_newer():
    # Equal updated_at unions tags from both devices
    a = _frag(updated_at="2026-01-05T00:00:00.000Z", tags=["a", "b"])
    b = _frag(updated_at="2026-01-05T00:00:00.000Z", tags=["b", "c"])
    assert merge.merge_fragment(a, b)["tags"] == ["a", "b", "c"]
    assert merge.merge_fragment(b, a)["tags"] == ["a", "b", "c"]

    # Strictly newer edit's tags win, including deleting tags
    older = _frag(updated_at="2026-01-05T00:00:00.000Z", tags=["stale", "keep"])
    newer = _frag(updated_at="2026-01-06T00:00:00.000Z", tags=["keep"])
    assert merge.merge_fragment(older, newer)["tags"] == ["keep"]
    assert merge.merge_fragment(newer, older)["tags"] == ["keep"]

    # Deleting all tags propagates when newer edit has tags=[]
    cleared = _frag(updated_at="2026-01-07T00:00:00.000Z", tags=[])
    assert merge.merge_fragment(older, cleared)["tags"] == []

    # Legacy payload missing 'tags' falls back to the other side
    no_tags_key = _frag(updated_at="2026-01-08T00:00:00.000Z")
    del no_tags_key["tags"]
    assert merge.merge_fragment(older, no_tags_key)["tags"] == ["keep", "stale"]


def test_tag_deletion_converges_in_sqlite(hippo_env):
    from hippocampus.storage import fragments as F
    from hippocampus.sync import client

    frag = F.create("tagged fact", summary="s", tags=["keep", "drop-me"])
    F.update_fields(frag.id, remove_tags=["drop-me"])
    ops = client.collect_ops("")
    assert len(ops) == 1
    assert ops[0]["payload"]["tags"] == ["keep"]

    # Re-create the removed tag locally via a direct DB insert as if it had an older copy,
    # then apply an older upsert (ignored) and a newer upsert with tags=["keep"] (removes "extra").
    with client.get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO fragment_tags(fragment_id, tag) VALUES (?, ?)", (frag.id, "extra"))
        conn.execute("UPDATE fragments SET updated_at = '2025-01-01T00:00:00.000000Z' WHERE id = ?", (frag.id,))
    client.apply_ops([ops[0]])
    assert F.get(frag.id).tags == ["keep"]


def test_merge_is_commutative_on_dynamics_and_content():
    a = _frag(content="A", updated_at="2026-01-02T00:00:00.000Z", accessed=2, confidence=0.4, tags=["a"])
    b = _frag(content="B", updated_at="2026-01-03T00:00:00.000Z", accessed=5, confidence=0.7, tags=["b"])
    ab, ba = merge.merge_fragment(a, b), merge.merge_fragment(b, a)
    for k in ("content", "accessed", "confidence", "updated_at", "tags", "created_at"):
        assert ab[k] == ba[k]


def test_changed_false_when_identical():
    local = _frag(tags=["a"])
    out = merge.merge_fragment(local, _frag(tags=["a"]))
    assert not merge.changed(local, out)


def test_below_threshold_cleared_when_confidence_recovers():
    local = _frag(confidence=0.01, below_threshold_since="2026-01-01T00:00:00.000Z")
    remote = _frag(confidence=0.3)
    assert merge.merge_fragment(local, remote)["below_threshold_since"] is None
    low = merge.merge_fragment(local, _frag(confidence=0.02, below_threshold_since="2025-12-01T00:00:00.000Z"))
    assert low["below_threshold_since"] == "2025-12-01T00:00:00.000Z"


def test_tombstone_rules():
    assert merge.tombstone_wins(None, "2026-01-01T00:00:00.000Z") is False
    local = _frag(updated_at="2026-01-02T00:00:00.000Z")
    assert merge.tombstone_wins(local, "2026-01-03T00:00:00.000Z") is True
    assert merge.tombstone_wins(local, "2026-01-01T00:00:00.000Z") is False


def test_association_merge():
    a = {"fragment_a": "x", "fragment_b": "y", "weight": 2.0, "co_accessed_count": 2, "last_co_accessed_at": "2026-01-01T00:00:00.000Z"}
    b = {"fragment_a": "x", "fragment_b": "y", "weight": 1.0, "co_accessed_count": 5, "last_co_accessed_at": "2026-02-01T00:00:00.000Z"}
    out = merge.merge_association(a, b)
    assert out == {"fragment_a": "x", "fragment_b": "y", "weight": 2.0, "co_accessed_count": 5, "last_co_accessed_at": "2026-02-01T00:00:00.000Z"}


def test_review_fields_follow_the_newer_edit():
    local = _frag(updated_at="2026-01-02T00:00:00.000Z", source_type="session-summary", review_state="candidate")
    remote = _frag(updated_at="2026-01-03T00:00:00.000Z", source_type="session-summary",
                   review_state="approved", superseded_by="frag_b")
    out = merge.merge_fragment(local, remote)
    assert out["review_state"] == "approved" and out["superseded_by"] == "frag_b"
    assert merge.changed(local, out)


def _pre_gate(**kw):
    record = _frag(**kw)
    del record["review_state"], record["superseded_by"]
    return record


def test_pre_gate_peer_keeps_local_review_fields():
    local = _frag(source_type="session-summary", review_state="approved", superseded_by="frag_b")
    remote = _pre_gate(content="edited", source_type="session-summary", updated_at="2026-02-01T00:00:00.000Z")
    out = merge.merge_fragment(local, remote)
    assert out["content"] == "edited"
    assert out["review_state"] == "approved" and out["superseded_by"] == "frag_b"


def test_pre_gate_record_without_local_gets_defaults():
    summary = merge.merge_fragment(None, _pre_gate(source_type="session-summary"))
    manual = merge.merge_fragment(None, _pre_gate(source_type="manual"))
    assert summary["review_state"] == "candidate" and summary["superseded_by"] is None
    assert manual["review_state"] == "approved" and manual["superseded_by"] is None


def test_pre_gate_pin_on_candidate_is_dropped():
    fresh = merge.merge_fragment(None, _pre_gate(source_type="auto-remembered", pinned=1))
    assert fresh["review_state"] == "candidate" and fresh["pinned"] == 0

    local = _frag(source_type="session-summary", review_state="candidate", pinned=0)
    remote = _pre_gate(source_type="session-summary", pinned=1, updated_at="2026-02-01T00:00:00.000Z")
    assert merge.merge_fragment(local, remote)["pinned"] == 0

    approved = _frag(source_type="session-summary", review_state="approved", pinned=1)
    assert merge.merge_fragment(approved, remote)["pinned"] == 1


def test_old_format_remote_is_compressed_before_max():
    local = _frag(confidence=0.6, evidence_at="2026-02-01T00:00:00.000Z", helped_count=1, hurt_count=0)
    remote = _frag(confidence=0.95)
    out = merge.merge_fragment(local, remote, rebase_compress=0.5)
    assert out["confidence"] == 0.725
    assert merge.merge_fragment(local, remote)["confidence"] == 0.95


def test_old_format_new_row_is_compressed():
    out = merge.merge_fragment(None, _frag(confidence=0.9), rebase_compress=0.5)
    assert out["confidence"] == 0.7


def test_newer_evidence_wins_and_counters_take_max():
    local = _frag(confidence=0.4, evidence_at="2026-02-02T00:00:00.000Z", helped_count=1, hurt_count=2)
    remote = _frag(confidence=0.8, evidence_at="2026-02-01T00:00:00.000Z", helped_count=3, hurt_count=0)
    out = merge.merge_fragment(local, remote)
    assert out["confidence"] == 0.4 and out["evidence_at"] == "2026-02-02T00:00:00.000Z"
    assert (out["helped_count"], out["hurt_count"]) == (3, 2)
    swapped = merge.merge_fragment(remote, local)
    assert swapped["confidence"] == 0.4


def test_evidence_side_beats_peer_without_evidence():
    local = _frag(confidence=0.4, evidence_at="2026-02-02T00:00:00.000Z", helped_count=0, hurt_count=1)
    remote = _frag(confidence=0.9, evidence_at=None, helped_count=0, hurt_count=0)
    assert merge.merge_fragment(local, remote)["confidence"] == 0.4


def test_demotion_produces_an_op(hippo_env):
    from hippocampus.dynamics import outcomes
    from hippocampus.storage import fragments as F
    from hippocampus.sync import client

    fid = F.create("demote me").id
    F.update_fields(fid, confidence=0.9)
    cutoff = F.get(fid).last_accessed_at or "9999"
    since = F.get(fid).updated_at
    assert client.collect_ops(since) == []
    outcomes.apply("sess_x", fid, "hurt", "strong", "explicit")
    ops = client.collect_ops(since)
    assert [o["entity_id"] for o in ops] == [fid]
    assert ops[0]["payload"]["confidence"] == 0.7 and ops[0]["payload"]["hurt_count"] == 1
    assert cutoff


def test_pulled_tombstone_keeps_original_time_and_is_not_echoed(hippo_env):
    from hippocampus.storage import fragments as F
    from hippocampus.sync import client

    fid = F.create("deleted long ago").id
    payload = client.collect_ops("")[0]["payload"]
    old = "2026-01-01T00:00:00.000000Z"
    payload["updated_at"] = "2025-12-31T00:00:00.000000Z"
    with client.get_conn() as conn:
        conn.execute("DELETE FROM fragments WHERE id = ?", (fid,))
        conn.execute("DELETE FROM fragment_tombstones")
    # A fresh device replays history: the upsert, then the old delete.
    client.apply_ops([
        {"entity": "fragment", "entity_id": fid, "op": "upsert", "payload": payload},
        {"entity": "tombstone", "entity_id": fid, "op": "delete", "payload": {"deleted_at": old}},
    ])
    assert F.get(fid) is None
    with client.get_ro_conn() as conn:
        row = conn.execute("SELECT deleted_at FROM fragment_tombstones WHERE fragment_id = ?", (fid,)).fetchone()
    assert row["deleted_at"] == old
    assert client.collect_ops("") == []
