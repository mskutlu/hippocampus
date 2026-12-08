"""Targeted unit tests for Phase 1 Workstream 1B fixes across dynamics, embeddings, mirror, and sync."""

from __future__ import annotations

import base64
import struct
import threading

import pytest
import yaml


def test_archival_flags_for_zero_decay_negative_feedback_and_outcomes(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.dynamics import boost, decay, outcomes
    from hippocampus.storage import fragments as F

    # 1. decay.py flags already-0.0 fragment that had below_threshold_since=None
    f_zero = F.create("already zero", summary="zero")
    F.update_fields(f_zero.id, confidence=0.0)
    assert F.get(f_zero.id).below_threshold_since is None
    res = decay.run_decay_cycle()
    assert res.fragments_flagged_for_archive >= 1
    assert F.get(f_zero.id).below_threshold_since is not None

    # 2. apply_negative_feedback (access mode) flags when dropping below ARCHIVE_THRESHOLD
    f_neg = F.create("almost forgotten", summary="neg")
    F.update_fields(f_neg.id, confidence=config.ARCHIVE_THRESHOLD)
    boost.apply_negative_feedback(f_neg.id, reason="stale")
    flagged = F.get(f_neg.id)
    assert flagged.confidence < config.ARCHIVE_THRESHOLD
    assert flagged.below_threshold_since is not None
    first_ts = flagged.below_threshold_since
    # Second negative feedback preserves original below_threshold_since timestamp
    boost.apply_negative_feedback(f_neg.id, reason="still stale")
    assert F.get(f_neg.id).below_threshold_since == first_ts

    # 3. outcomes.apply sets below_threshold_since on hurt < threshold and clears on helped >= threshold
    monkeypatch.setenv("HIPPO_CONFIDENCE_MODEL", "evidence")
    f_ev = F.create("evidence frag", summary="ev")
    F.update_fields(f_ev.id, confidence=0.10)
    outcomes.apply("sess_1", f_ev.id, "hurt", "strong", "explicit")
    after_hurt = F.get(f_ev.id)
    assert after_hurt.confidence == 0.0
    assert after_hurt.below_threshold_since is not None

    outcomes.apply("sess_1", f_ev.id, "helped", "strong", "mark")
    after_help = F.get(f_ev.id)
    assert after_help.confidence >= config.ARCHIVE_THRESHOLD
    assert after_help.below_threshold_since is None


def test_small_boost_asymptotic_and_preserves_last_accessed_at(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.dynamics import boost
    from hippocampus.storage import associations, fragments as F

    monkeypatch.setenv("HIPPO_CLUSTER_BOOST_FACTOR", "0.5")
    anchor = F.create("anchor", summary="a")
    neighbor = F.create("neighbor", summary="n")
    F.update_fields(neighbor.id, confidence=0.8)
    assert F.get(neighbor.id).last_accessed_at is None
    associations.strengthen(anchor.id, neighbor.id)

    boost.boost_many([anchor.id], client="pytest", cluster_propagate=True)

    nb_after = F.get(neighbor.id)
    expected_delta = (config.BOOST_DELTA * 0.5) * (1.0 - 0.8)
    assert nb_after.confidence == pytest.approx(0.8 + expected_delta)
    assert nb_after.last_accessed_at is None

    # Low-confidence neighbor below threshold stays flagged until recovery reaches ARCHIVE_THRESHOLD
    low_nb = F.create("low neighbor", summary="ln")
    F.update_fields(low_nb.id, confidence=0.01, below_threshold_since="2026-01-01T00:00:00.000000Z")
    boost._small_boost(low_nb.id, 0.005, context_tag="cluster:x")
    low_after = F.get(low_nb.id)
    assert low_after.confidence < config.ARCHIVE_THRESHOLD
    assert low_after.below_threshold_since == "2026-01-01T00:00:00.000000Z"
    assert low_after.last_accessed_at is None


def test_outcomes_apply_single_txn_atomicity_and_shadow_settle_chunking(hippo_env, monkeypatch):
    from hippocampus.dynamics import outcomes
    from hippocampus.storage import fragments as F
    from hippocampus.storage.db import get_conn, get_ro_conn

    monkeypatch.setenv("HIPPO_CONFIDENCE_MODEL", "evidence")
    f = F.create("atomic", summary="atom")

    # Force UPDATE fragments to fail inside the single transaction -> fragment_outcomes must roll back
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TRIGGER abort_frag_update BEFORE UPDATE ON fragments
            BEGIN
                SELECT RAISE(ABORT, 'simulated failure');
            END
            """
        )

    with pytest.raises(Exception, match="simulated failure"):
        outcomes.apply("sess_atom", f.id, "helped", "strong", "mark")

    with get_ro_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM fragment_outcomes WHERE session_id = 'sess_atom' AND fragment_id = ?",
            (f.id,),
        ).fetchall()
    assert rows == []
    assert F.get(f.id).confidence == 0.5

    with get_conn() as conn:
        conn.execute("DROP TRIGGER abort_frag_update")

    # Shadow settle >900 IDs chunks cleanly without hitting SQLITE_MAX_VARIABLE_NUMBER
    monkeypatch.setenv("HIPPO_CONFIDENCE_MODEL", "shadow")
    with get_conn() as conn:
        ids = [f"frag_bulk_{i}" for i in range(950)]
        conn.executemany(
            "INSERT INTO fragments(id, content, summary, confidence) VALUES (?, 'c', 's', 0.5)",
            [(fid,) for fid in ids],
        )
    inserted = outcomes._record_shadow_settle("sess_bulk", [(fid, "helped") for fid in ids])
    assert inserted == 950


def test_ranking_top_n_surfaces_recent_moderate_over_200_high_conf(hippo_env):
    from datetime import datetime, timezone

    from hippocampus.dynamics import ranking
    from hippocampus.storage import fragments as F
    from hippocampus.storage.db import get_conn

    # Insert >200 never-accessed high-confidence fragments (score = 0.95 * 0.7 = 0.665)
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO fragments(id, content, summary, confidence, review_state) VALUES (?, ?, ?, 0.95, 'approved')",
            [(f"frag_hi_{i:03d}", f"high {i}", f"s{i}") for i in range(230)],
        )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    recent = F.create("moderate but fresh", summary="recent", tags=["hot"])
    F.update_fields(recent.id, confidence=0.60, last_accessed_at=now_iso)
    # score ≈ 0.60 * 0.7 + 1.0 * 0.3 = 0.72 > 0.665

    top = ranking.top_n(limit=5)
    assert top[0].id == recent.id
    assert top[0].tags == ["hot"]


def test_autoremember_sentence_offsets_and_fast_dedup(hippo_env, monkeypatch):
    from hippocampus.dynamics import autoremember
    from hippocampus.storage import fragments as F

    monkeypatch.setenv("HIPPO_AUTOREMEMBER_MIN_CHARS", "10")
    prompt = "First sentence.   \n\nSecond sentence!   Always verify migrations before deploy.   Last sentence."
    rule = autoremember.detect(prompt)
    assert rule is not None
    assert rule.trigger == "always"
    assert rule.sentence == "Always verify migrations before deploy."
    assert rule.context == "Second sentence! Always verify migrations before deploy. Last sentence."

    # Dedup uses DB query rather than frag_store.list_all scan
    def forbid_list_all(*a, **kw):
        raise AssertionError("list_all should not be called by auto_remember_from_prompt")

    monkeypatch.setattr(F, "list_all", forbid_list_all)
    first = autoremember.auto_remember_from_prompt(prompt, client="pytest")
    assert first is not None
    second = autoremember.auto_remember_from_prompt(prompt, client="pytest")
    assert second is None


def test_dedup_model_isolation_and_python_fallback(hippo_env, monkeypatch):
    from hippocampus import embeddings
    from hippocampus.embeddings import dedup, store
    from hippocampus.storage import fragments as F

    class StubProvider:
        model = "model-a"
        dim = 2

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    a1 = F.create("a1", summary="a1")
    a2 = F.create("a2", summary="a2")
    b1 = F.create("b1", summary="b1")
    b2 = F.create("b2", summary="b2")

    # Different models, different dimensions
    store.put_many([
        (a1.id, [1.0, 0.0], "model-a"),
        (a2.id, [0.99, 0.01], "model-a"),
        (b1.id, [1.0, 0.0, 0.0], "model-b"),
        (b2.id, [0.99, 0.01, 0.0], "model-b"),
    ])

    # With provider loaded, only model-a is scanned
    embeddings.set_provider(StubProvider())
    try:
        pairs = dedup.find_duplicates(threshold=0.90)
        assert {frozenset((p.keeper, p.loser)) for p in pairs} == {frozenset((a1.id, a2.id))}
    finally:
        embeddings.reset_provider()

    # Without provider, both models are grouped separately without dim mismatch errors
    pairs_all = dedup.find_duplicates(threshold=0.90)
    assert {frozenset((p.keeper, p.loser)) for p in pairs_all} == {
        frozenset((a1.id, a2.id)),
        frozenset((b1.id, b2.id)),
    }

    # Verify pure-Python fallback path produces identical results when numpy is unavailable
    import builtins

    real_import = builtins.__import__

    def no_numpy(name, *args, **kwargs):
        if name == "numpy":
            raise ImportError("no numpy")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_numpy)
    pairs_py = dedup.find_duplicates(threshold=0.90)
    assert {frozenset((p.keeper, p.loser)) for p in pairs_py} == {
        frozenset((a1.id, a2.id)),
        frozenset((b1.id, b2.id)),
    }


def test_apply_embedding_validation_created_at_and_pull_seq(hippo_env, monkeypatch):
    from hippocampus.embeddings import search, store
    from hippocampus.storage import fragments as F
    from hippocampus.sync import client

    monkeypatch.setenv("HIPPO_EMBEDDING_MODEL", "m")
    f = F.create("embed target", summary="emb")
    valid_blob = struct.pack("<3f", 1.0, 0.0, 0.0)
    valid_b64 = base64.b64encode(valid_blob).decode("ascii")

    with client.get_conn() as conn:
        # Invalid base64, zero dim, and byte-length mismatch are all rejected
        assert client._apply_embedding(conn, f.id, {"model": "m", "dim": 3, "vector_b64": "!!not-b64!!"}) is False
        assert client._apply_embedding(conn, f.id, {"model": "m", "dim": 0, "vector_b64": ""}) is False
        assert client._apply_embedding(conn, f.id, {"model": "m", "dim": 4, "vector_b64": valid_b64}) is False

        assert client._apply_embedding(conn, f.id, {"model": "m", "dim": 3, "vector_b64": valid_b64}) is True
        conn.execute("UPDATE fragment_embeddings SET created_at = '2020-01-01T00:00:00.000Z' WHERE fragment_id = ?", (f.id,))

    # Warm _MATRIX_CACHE with old vector
    ids, mat1 = search._matrix_for("m")
    assert ids == [f.id]
    assert pytest.approx(float(mat1[0][0])) == 1.0

    # Overwrite via _apply_embedding -> created_at updates and cache invalidates
    new_blob = struct.pack("<3f", 0.0, 1.0, 0.0)
    new_b64 = base64.b64encode(new_blob).decode("ascii")
    with client.get_conn() as conn:
        assert client._apply_embedding(conn, f.id, {"model": "m", "dim": 3, "vector_b64": new_b64}) is True
        ts = conn.execute("SELECT created_at FROM fragment_embeddings WHERE fragment_id = ?", (f.id,)).fetchone()["created_at"]
    assert ts > "2020-01-01T00:00:00.000Z"
    assert store.get(f.id)[0] == pytest.approx([0.0, 1.0, 0.0])

    ids2, mat2 = search._matrix_for("m")
    assert ids2 == [f.id]
    assert pytest.approx(float(mat2[0][1])) == 1.0

    # pull() updates last_pull_seq even when ops is empty
    out = client.pull(lambda method, path, body: {"ops": [], "next_seq": 42, "more": False})
    assert out["next_seq"] == 42
    assert client.get_state("last_pull_seq") == "42"


def test_obsidian_mirror_frontmatter_and_unique_tmp(hippo_env, monkeypatch):
    from pathlib import Path

    from hippocampus.storage import fragments as F
    from hippocampus.sync import obsidian_mirror

    f = F.create("mirror fields", summary="mf", project="acme")
    F.update_fields(f.id, helped_delta=2, hurt_delta=1, superseded_by="frag_next")
    mirror_path = hippo_env["fragments_dir"] / f"{f.id}.md"
    raw = mirror_path.read_text(encoding="utf-8")
    _, fm_block, _ = raw.split("---", 2)
    fm = yaml.safe_load(fm_block)
    assert fm["project"] == "acme"
    assert fm["review_state"] == "approved"
    assert fm["superseded_by"] == "frag_next"
    assert fm["helped_count"] == 2
    assert fm["hurt_count"] == 1

    # Verify write_fragment uses PID+TID temp filename and cleans up cleanly
    seen_tmps: list[Path] = []
    real_replace = obsidian_mirror.os.replace

    def spy_replace(src, dst):
        seen_tmps.append(Path(src))
        return real_replace(src, dst)

    monkeypatch.setattr(obsidian_mirror.os, "replace", spy_replace)
    obsidian_mirror.write_fragment(F.get(f.id).to_dict())
    assert len(seen_tmps) == 1
    expected_prefix = f".{f.id}.{obsidian_mirror.os.getpid()}.{threading.get_ident()}.tmp"
    assert seen_tmps[0].name == expected_prefix
    assert not seen_tmps[0].exists()


def test_apply_ops_invokes_mirror_hooks_and_matrix_cache_db_isolation(hippo_env, tmp_path, monkeypatch):
    from hippocampus import config, embeddings
    from hippocampus.embeddings import search, store
    from hippocampus.storage import db, fragments as F
    from hippocampus.sync import client

    # 1. apply_ops writes and deletes mirror files via hooks after commit
    remote_payload = {
        "id": "frag_sync_mirror",
        "content": "synced content",
        "summary": "synced summary",
        "source_type": "manual",
        "source_ref": None,
        "confidence": 0.5,
        "accessed": 0,
        "last_accessed_at": None,
        "created_at": "2026-01-01T00:00:00.000000Z",
        "updated_at": "2026-01-01T00:00:00.000000Z",
        "pinned": 0,
        "below_threshold_since": None,
        "project": None,
        "review_state": "approved",
        "superseded_by": None,
        "tags": ["synced"],
    }
    client.apply_ops([
        {"entity": "fragment", "entity_id": "frag_sync_mirror", "op": "upsert", "payload": remote_payload},
    ])
    mirror_file = hippo_env["fragments_dir"] / "frag_sync_mirror.md"
    assert mirror_file.exists()
    assert "synced content" in mirror_file.read_text(encoding="utf-8")

    client.apply_ops([
        {"entity": "tombstone", "entity_id": "frag_sync_mirror", "op": "delete", "payload": {"deleted_at": "2026-01-02T00:00:00.000000Z"}},
    ])
    assert not mirror_file.exists()

    # 2. reindex uses batch put_many and _MATRIX_CACHE isolates per DB_PATH
    class StubProvider:
        model = "stub-reidx"
        dim = 2

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    embeddings.set_provider(StubProvider())
    try:
        f1 = F.create("first", summary="one")
        f2 = F.create("second", summary="two")
        res = search.reindex(batch=2)
        assert res["status"] == "ok" and res["embedded"] == 2
        ids_db1, _ = search._matrix_for("stub-reidx")
        assert set(ids_db1) == {f1.id, f2.id}

        db2 = tmp_path / "other.db"
        db.init_db(db2)
        monkeypatch.setattr(config, "DB_PATH", db2)
        f3 = F.create("other db frag", summary="three")
        store.put(f3.id, [0.0, 1.0], model="stub-reidx")
        ids_db2, _ = search._matrix_for("stub-reidx")
        assert ids_db2 == [f3.id]
    finally:
        embeddings.reset_provider()


def test_sync_server_connect_closes_rolls_back_and_read_ops_snapshot(hippo_env, tmp_path, monkeypatch):
    import sqlite3

    from hippocampus.sync import server as sync_server

    db_path = tmp_path / "srv" / "sync.db"
    opened_conns: list[sqlite3.Connection] = []
    real_connect = sync_server.sqlite3.connect

    def spy_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened_conns.append(conn)
        return conn

    monkeypatch.setattr(sync_server.sqlite3, "connect", spy_connect)

    # Normal exit commits and closes; exception rolls back and closes
    sync_server.append_ops(db_path, "dev_a", [{"entity": "fragment", "entity_id": "f1", "op": "upsert", "payload": {}}])
    with pytest.raises(RuntimeError, match="boom"):
        with sync_server._connect(db_path) as conn:
            conn.execute(
                "INSERT INTO ops(device, entity, entity_id, op, payload, received_at) VALUES ('dev_a', 'fragment', 'f2', 'upsert', '{}', '2026-01-01T00:00:00Z')"
            )
            raise RuntimeError("boom")

    # Every opened connection is closed (executing on a closed sqlite3.Connection raises ProgrammingError)
    assert len(opened_conns) == 2
    for c in opened_conns:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")

    # Rolled-back insert f2 must not persist, and schema key is cached
    ops, head, more = sync_server.read_ops(db_path, 0, "dev_b")
    assert [o["entity_id"] for o in ops] == ["f1"]
    assert head == 1 and more is False
    assert (str(db_path.resolve()), db_path.stat().st_ino) in sync_server._INITIALIZED_DBS


