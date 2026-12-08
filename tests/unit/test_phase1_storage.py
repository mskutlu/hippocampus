"""Phase 1 Workstream 1A tests: SQLite concurrency, indexes, config, and storage fixes."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest


def test_get_conn_uses_begin_immediate_and_rollback_guard(hippo_env):
    from hippocampus import config
    from hippocampus.storage import db

    # 1. BEGIN IMMEDIATE acquires a write lock immediately upon entering get_conn().
    with db.get_conn() as conn:
        assert conn.in_transaction is True
        other = sqlite3.connect(config.DB_PATH, isolation_level=None, timeout=0.0)
        try:
            other.execute("PRAGMA busy_timeout = 0")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()

    # 2. Exception inside get_conn() rolls back cleanly.
    with pytest.raises(RuntimeError, match="boom"):
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO fragments(id, content, summary) VALUES ('frag_rb', 'x', 'x')"
            )
            raise RuntimeError("boom")
    with db.get_ro_conn() as conn:
        assert conn.execute("SELECT 1 FROM fragments WHERE id = 'frag_rb'").fetchone() is None

    # 3. Failure before a transaction starts (e.g., locked BEGIN IMMEDIATE) must not raise
    #    "cannot rollback - no transaction is active".
    blocker = sqlite3.connect(config.DB_PATH, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute(
            "INSERT INTO fragments(id, content, summary) VALUES ('frag_blk', 'blk', 'blk')"
        )
        # Force immediate failure when get_conn tries BEGIN IMMEDIATE.
        orig_apply = db._apply_pragmas

        def _zero_timeout(c, *, read_only=False):
            orig_apply(c, read_only=read_only)
            c.execute("PRAGMA busy_timeout = 0")

        old_apply = db._apply_pragmas
        db._apply_pragmas = _zero_timeout
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                with db.get_conn():
                    pass
        finally:
            db._apply_pragmas = old_apply
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_get_ro_conn_skips_secure_file_calls(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.storage import db

    calls: list[Path] = []
    monkeypatch.setattr(config, "secure_file", lambda p: calls.append(Path(p)))
    with db.get_ro_conn() as conn:
        conn.execute("SELECT 1").fetchone()
    assert calls == []


def test_init_db_uses_advisory_migrate_lock(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.storage import db

    ops: list[int] = []
    if db.fcntl is not None:
        orig_flock = db.fcntl.flock

        def _spy_flock(fd, op):
            ops.append(op)
            return orig_flock(fd, op)

        monkeypatch.setattr(db.fcntl, "flock", _spy_flock)

    db.init_db(config.DB_PATH)
    lock_file = config.DB_PATH.with_name(f"{config.DB_PATH.name}.migrate.lock")
    assert lock_file.exists()
    if db.fcntl is not None:
        assert ops == [db.fcntl.LOCK_EX, db.fcntl.LOCK_UN]


def test_migration_018_indexes_exist(hippo_env):
    from hippocampus.storage import db

    expected = {
        "idx_session_transcript_created",
        "idx_feedback_log_created",
        "idx_fragments_updated_at",
        "idx_associations_last_co_accessed",
    }
    with db.get_ro_conn() as conn:
        version_row = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 18"
        ).fetchone()
        idx_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    assert version_row is not None
    assert expected.issubset({r["name"] for r in idx_rows})


def test_config_env_override_and_defaults_and_redaction(hippo_env, monkeypatch):
    from hippocampus import config

    # float
    monkeypatch.setenv("HIPPO_SEMANTIC_WEIGHT", "0.25")
    assert config.get_setting("semantic_weight") == 0.25
    assert isinstance(config.get_setting("semantic_weight"), float)
    monkeypatch.setenv("HIPPO_SEMANTIC_WEIGHT", "not-a-float")
    assert config.get_setting("semantic_weight") == "not-a-float"

    # list / dict JSON parsing + fallback
    monkeypatch.setenv("HIPPO_AUTOREMEMBER_IGNORE_PATTERNS", '["^foo", "^bar"]')
    assert config.get_setting("autoremember_ignore_patterns") == ["^foo", "^bar"]
    monkeypatch.setenv("HIPPO_AUTOREMEMBER_IGNORE_PATTERNS", "not-json")
    assert config.get_setting("autoremember_ignore_patterns") == "not-json"

    monkeypatch.setenv("HIPPO_A2A_PEER_POLICY", '{"codex@mbp": "act"}')
    assert config.get_setting("a2a_peer_policy") == {"codex@mbp": "act"}

    # None default: numeric string stays str unless in _OPTIONAL_INT_KEYS
    monkeypatch.setenv("HIPPO_SYNC_TOKEN", "123456")
    tok = config.get_setting("sync_token")
    assert tok == "123456"
    assert isinstance(tok, str)

    monkeypatch.setenv("HIPPO_EMBEDDING_TRUNCATE_DIM", "256")
    assert config.get_setting("embedding_truncate_dim") == 256
    assert isinstance(config.get_setting("embedding_truncate_dim"), int)

    # New defaults & redaction of sync_e2e_key
    assert config.get_setting("sync_require_device_tokens") is False
    assert config.get_setting("sync_e2e_key") is None
    assert config.get_setting("recall_candidate_penalty") == 0.5
    assert config.get_setting("recall_graph_boost") == 0.15
    assert config.get_setting("recall_graph_hops") == 1

    red = config.redacted({"sync_e2e_key": "abcdsecret999"})
    assert red["sync_e2e_key"] == f"abcd{config.REDACTED_MARK}"


def test_config_mtime_cache_hits_and_invalidates(hippo_env, monkeypatch):
    from hippocampus import config

    config.set_setting("working_block_mode", "shared")

    reads = 0
    orig_loads = json.loads

    def _counting_loads(text, *args, **kwargs):
        nonlocal reads
        reads += 1
        return orig_loads(text, *args, **kwargs)

    monkeypatch.setattr(config.json, "loads", _counting_loads)
    assert config.get_setting("working_block_mode") == "shared"
    assert config.get_setting("working_block_mode") == "shared"
    assert reads == 0  # populated by set_setting

    # External edit updates file with different size/mtime
    cfg_file = config.config_path()
    payload = json.dumps({"working_block_mode": "per_client", "extra": 123}, indent=2) + "\n"
    cfg_file.write_text(payload, encoding="utf-8")
    st = cfg_file.stat()
    os.utime(cfg_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    assert config.get_setting("working_block_mode") == "per_client"
    assert reads == 1
    assert config.get_setting("working_block_mode") == "per_client"
    assert reads == 1

    # Missing file clears cleanly
    cfg_file.unlink()
    assert config.get_setting("working_block_mode") == "per_client"


def test_fragments_update_missing_canonicalize_and_fts_superseded(hippo_env, monkeypatch):
    from hippocampus.storage import fragments as F
    from hippocampus.storage import db

    monkeypatch.setenv("HIPPO_TAG_CANONICALIZE_THRESHOLD", "0.85")

    # Missing fragment with add_tags returns None cleanly (no FK IntegrityError)
    assert F.update_fields("frag_missing", add_tags=["alpha", "beta"]) is None

    # update_fields canonicalizes add_tags against existing tags
    seed = F.create("seed fact", summary="seed", tags=["warehouse"])
    target = F.create("other fact", summary="other")
    updated = F.update_fields(target.id, add_tags=["warehouses"])
    assert updated is not None
    assert updated.tags == ["warehouse"]
    assert seed.tags == ["warehouse"]

    # search_fts excludes superseded fragments BEFORE LIMIT
    f1 = F.create("zodiac migration step one", summary="z1")
    f2 = F.create("zodiac migration step two", summary="z2")
    f3 = F.create("zodiac migration step three", summary="z3")
    F.update_fields(f1.id, confidence=0.95, superseded_by=f3.id)
    F.update_fields(f2.id, confidence=0.90, superseded_by=f3.id)
    F.update_fields(f3.id, confidence=0.40)

    hits = F.search_fts("zodiac", limit=1)
    assert [h.id for h in hits] == [f3.id]

    # Batch helpers support >900 ids (chunked)
    ids = [f"frag_bulk_{i:04d}" for i in range(950)]
    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO fragments(id, content, summary) VALUES (?, ?, ?)",
            [(fid, f"bulk {fid}", "bulk") for fid in ids],
        )
        conn.executemany(
            "INSERT INTO fragment_tags(fragment_id, tag) VALUES (?, ?)",
            [(fid, "bulk-tag") for fid in ids],
        )
        conn.execute(
            "INSERT INTO associations(fragment_a, fragment_b, weight) VALUES (?, ?, 3.0)",
            (ids[0], ids[-1]),
        )
        tags_map = F._fetch_tags_map(conn, ids)
        assoc_map = F._fetch_associations_map(conn, ids)
    assert len(tags_map) == 950
    assert tags_map[ids[-1]] == ["bulk-tag"]
    assert assoc_map[ids[0]] == [ids[-1]]
    assert assoc_map[ids[-1]] == [ids[0]]

    # list_all, iter_all, list_by_tag, list_candidates return hydrated tags
    cand = F.create("auto candidate", summary="cand", source_type="auto-remembered", tags=["warehouse"])
    assert any(c.id == cand.id and c.tags == ["warehouse"] for c in F.list_candidates(limit=10))
    assert any(f.id == target.id and f.tags == ["warehouse"] for f in F.list_by_tag("warehouse"))
    assert any(f.id == target.id and f.tags == ["warehouse"] for f in F.list_all(limit=20))
    assert any(f.id == target.id and f.tags == ["warehouse"] for f in F.iter_all())


def test_associations_get_associated_uses_union_all_indexes(hippo_env):
    from hippocampus.storage import associations, db, fragments as F

    a = F.create("a", summary="a")
    b = F.create("b", summary="b")
    c = F.create("c", summary="c")
    lo, mid, hi = sorted([a.id, b.id, c.id])
    associations.strengthen(lo, mid, weight_delta=2.0)
    associations.strengthen(mid, hi, weight_delta=5.0)

    edges = associations.get_associated(mid, limit=10)
    assert [e[0] for e in edges] == [hi, lo]
    assert edges[0][1] == 5.0
    assert edges[1][1] == 2.0

    with db.get_ro_conn() as conn:
        plan = conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT other, weight, co_accessed_count FROM (
                SELECT fragment_b AS other, weight, co_accessed_count
                FROM associations WHERE fragment_a = ?
                UNION ALL
                SELECT fragment_a AS other, weight, co_accessed_count
                FROM associations WHERE fragment_b = ?
            )
            ORDER BY weight DESC
            LIMIT ?
            """,
            (mid, mid, 10),
        ).fetchall()
    details = " | ".join(r["detail"] for r in plan)
    assert "SCAN associations" not in details


def test_tag_canonical_single_sql_query_in_batch(hippo_env, monkeypatch):
    from hippocampus.storage import fragments as F, tag_canonical

    monkeypatch.setenv("HIPPO_TAG_CANONICALIZE_THRESHOLD", "0.85")
    F.create("seed", summary="seed", tags=["warehouse"])

    calls = 0
    orig_existing = tag_canonical._existing_tags

    def _spy():
        nonlocal calls
        calls += 1
        return orig_existing()

    monkeypatch.setattr(tag_canonical, "_existing_tags", _spy)
    out = tag_canonical.canonicalize(["warehouses", "Warehouse", "alpha", "alphas"])
    assert calls == 1
    assert out == ["warehouse", "alpha"]


def test_ledger_grouped_for_render_accepts_generator(hippo_env):
    from hippocampus.storage import ledger, sessions

    sid = sessions.open_session("pytest")
    ledger.log_entry(sid, "pytest", "goal", "Ship phase 1")
    ledger.log_entry(sid, "pytest", "ask", "Fix bugs")
    ledger.log_entry(sid, "pytest", "done", "Fixed bugs")
    entries = ledger.current_entries(sid)

    grouped = ledger.grouped_for_render(e for e in entries)
    assert grouped["goal"].content == "Ship phase 1"
    assert grouped["turn_count"] == 3


def test_backup_permissions_and_prune_pre_purge_and_tag_prune(hippo_env, monkeypatch):
    from hippocampus.storage import backup, fragments

    fragments.create("important backup")
    open_calls: list[tuple[str, int, int]] = []
    orig_open = os.open

    def _spy_open(path, flags, mode=0o777, *args, **kwargs):
        open_calls.append((str(path), flags, mode))
        return orig_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(backup.os, "open", _spy_open)
    created = backup.create(retention=10)
    bpath = Path(created["path"])
    assert stat.S_IMODE(bpath.stat().st_mode) == 0o600
    assert any(
        p == str(bpath) and mode == 0o600 and (flags & os.O_CREAT) for p, flags, mode in open_calls
    )

    bdir = bpath.parent
    old_purge = bdir / "pre-purge-20200101T000000000000Z.db"
    old_tag = bdir / "pre-tag-prune-20200101T000001000000Z.db"
    old_purge.write_bytes(b"old")
    old_tag.write_bytes(b"old")
    os.utime(old_purge, (1_000_000, 1_000_000))
    os.utime(old_tag, (1_000_001, 1_000_001))

    removed = backup.prune(bdir, retention=1)
    assert str(old_purge) in removed
    assert str(old_tag) in removed
    assert not old_purge.exists()
    assert not old_tag.exists()
    assert bpath.exists()


def test_handoff_write_skips_unchanged_across_timestamps_and_is_0600(hippo_env):
    from hippocampus import handoff
    from hippocampus.storage import ledger, sessions

    sid = sessions.open_session("pytest")
    ledger.log_entry(sid, "pytest", "goal", "Atomic handoff")
    entries = ledger.current_entries(sid)

    path, changed = handoff.write_handoff(session_id=sid, client="pytest", entries=entries)
    assert changed is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # Replace the `- **updated**: ...` line with an older timestamp to simulate elapsed seconds.
    old_text = path.read_text(encoding="utf-8")
    lines = old_text.splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith("- **updated**: "):
            lines[i] = "- **updated**: 2020-01-01T00:00:00Z UTC"
            break
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    _, changed_again = handoff.write_handoff(session_id=sid, client="pytest", entries=entries)
    assert changed_again is False
    # No leftover temp files in handoff directory
    assert [p.name for p in path.parent.iterdir()] == [f"{sid}.md"]


def test_projects_resolve_invalidates_on_mtime_and_backfill_bumps_updated_at(
    hippo_env, monkeypatch, tmp_path
):
    from hippocampus import projects
    from hippocampus.storage import db, fragments as F

    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "work" / "acme-service"
    repo.mkdir(parents=True)

    # First resolution with empty/missing projects.json -> None (cached)
    assert projects.resolve(repo) is None

    # External CLI edit writes projects.json directly (without calling projects.save())
    pfile = projects.projects_path()
    pfile.write_text(
        json.dumps(
            {"acme": {"remotes": [], "paths": ["~/work/acme-*"], "aliases": ["acme-*"]}}
        )
        + "\n",
        encoding="utf-8",
    )
    st = pfile.stat()
    os.utime(pfile, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    assert projects.resolve(repo) == "acme"

    # Backfill bumps updated_at so synced fragments propagate
    frag = F.create("acme deploy rule", summary="acme", tags=["acme-api"])
    old_ts = "2020-01-01T00:00:00.000000Z"
    with db.get_conn() as conn:
        conn.execute("UPDATE fragments SET updated_at = ? WHERE id = ?", (old_ts, frag.id))

    res = projects.backfill(dry_run=False)
    assert res["assigned"] == {"acme": 1}
    after = F.get(frag.id)
    assert after is not None
    assert after.project == "acme"
    assert after.updated_at > old_ts
