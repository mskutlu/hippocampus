"""Phase 2 Workstream 2A unit tests: A2A batch lockdown, secret guard, and store.connect_ro."""

from __future__ import annotations

import sqlite3
import time

import pytest


@pytest.fixture
def a2a_on(hippo_env, monkeypatch):
    monkeypatch.setenv("HIPPOCAMPUS_A2A_ENABLED", "1")
    monkeypatch.setenv("HIPPOCAMPUS_CLIENT", "claude-code")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    for k in ("sync_url", "sync_token"):
        monkeypatch.delenv("HIPPO_" + k.upper(), raising=False)


def test_inbox_mixed_batch_uses_strictest_policy_and_trust(a2a_on, monkeypatch):
    from hippocampus.a2a import channel, guard, policy, state, store, tools
    from hippocampus.sync import client as sync_client

    dev = sync_client.device_id()
    act_sender = f"codex@{dev}/s-act"
    ans_sender = "codex@stranger/s-ans"

    policy.set_for(act_sender, "act")
    policy.set_for(ans_sender, "answer")
    monkeypatch.setattr(channel, "_hub_devices", lambda: frozenset())

    me = tools._me()[0]
    # Deliver answer/unknown first, then act/own_device second so rows[0] (newest) is act+own_device
    # and rows[1] (older) is answer+unknown.
    store.store_received(
        store.db_path(),
        me,
        [{"msg_id": "m_ans", "from": ans_sender, "thread_id": "t1", "hop": 0, "content": "untrusted"}],
    )
    time.sleep(0.01)
    store.store_received(
        store.db_path(),
        me,
        [{"msg_id": "m_act", "from": act_sender, "thread_id": "t2", "hop": 0, "content": "trusted"}],
    )

    out = tools.inbox()
    assert [m["id"] for m in out["messages"]] == ["m_act", "m_ans"]
    assert out["messages"][0]["policy"] == "act" and out["messages"][0]["trust"] == "own_device"
    assert out["messages"][1]["policy"] == "answer" and out["messages"][1]["trust"] == "unknown"

    turn = state.active_peer_turn("cc-s1")
    assert turn is not None
    assert turn["policy"] == "answer"
    assert turn["trust"] == "unknown"
    assert turn["sender"] == ans_sender
    assert turn["msg_id"] == "m_ans"

    # Even if peer_policy passed to decide() is "act", turn["policy"] == "answer" keeps lockdown active.
    assert guard.decide("Bash", {"command": "ls"}, "/tmp/p", "/tmp/p", turn, "act") is not None
    assert guard.pretooluse({"session_id": "s1", "cwd": "/tmp/p", "tool_name": "Bash", "tool_input": {}}, {}) is not None

    # Even if the representative sender were later flipped to act, turn["policy"] == "answer" still locks down.
    policy.set_for(ans_sender, "act")
    assert guard.decide("Bash", {"command": "ls"}, "/tmp/p", "/tmp/p", turn, "act") is not None
    assert guard.pretooluse({"session_id": "s1", "cwd": "/tmp/p", "tool_name": "Bash", "tool_input": {}}, {}) is not None

    # tools.peer_gate() stays locked down for writes, remember(), and send_message() to the act peer.
    assert tools.peer_gate("forget", {"fragment_id": "f1"})["a2a_peer_turn"] is True
    assert tools.peer_gate("remember", {"content": "should quarantine"})["quarantined"] is True
    assert "refused" in tools.peer_gate("send_message", {"to": act_sender, "content": "hi"})["error"]


def test_inbox_all_act_own_device_allows_guard_decide(a2a_on, monkeypatch):
    from hippocampus.a2a import channel, guard, policy, state, store, tools
    from hippocampus.sync import client as sync_client

    dev = sync_client.device_id()
    act_sender = f"codex@{dev}/s-act"
    policy.set_for(act_sender, "act")
    monkeypatch.setattr(channel, "_hub_devices", lambda: frozenset())

    me = tools._me()[0]
    store.store_received(
        store.db_path(),
        me,
        [{"msg_id": "m_act_only", "from": act_sender, "thread_id": "t1", "hop": 0, "content": "ok"}],
    )
    tools.inbox()
    turn = state.active_peer_turn("cc-s1")
    assert turn is not None
    assert turn["policy"] == "act"
    assert turn["trust"] == "own_device"
    assert guard.decide("Bash", {"command": "ls"}, "/tmp/p", "/tmp/p", turn, "act") is None
    assert guard.decide("Bash", {"command": "ls"}, "/tmp/p", "/tmp/p", {**turn, "policy": None}, "act") is None


def test_guard_blocks_expanded_secret_dirs_and_filenames(tmp_path):
    from hippocampus.a2a import guard

    home = tmp_path / "home"
    proj = tmp_path / "workspace"
    # Place `home` inside a parent project only to exercise SECRET_HOME_DIRS directly via _read_problem,
    # and also test project-local secret filenames inside `proj`.
    proj.mkdir()
    turn = {"session_key": "cc-s1", "msg_id": "m1", "sender": "codex@peer/x", "thread_id": "t", "hop": 0}

    secret_home_targets = [
        ".kube/config",
        ".docker/config.json",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".claude/settings.json",
        ".cursor/mcp.json",
        ".codex/auth.json",
    ]
    for rel in secret_home_targets:
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret")
        # Project is `tmp_path`, so `home/<rel>` is inside project_dir; SECRET_HOME_DIRS must still block it.
        reason = guard.decide("Read", {"file_path": str(target)}, str(tmp_path), str(tmp_path), turn, "answer", home)
        assert reason and "secret path" in reason, rel

    secret_project_files = [
        "cert.p12",
        "bundle.pfx",
        "keystore.jks",
        "auth_token.txt",
        "db_password.yml",
    ]
    for fname in secret_project_files:
        f = proj / fname
        f.write_text("secret")
        reason = guard.decide("Read", {"file_path": str(f)}, str(proj), str(proj), turn, "answer", home)
        assert reason and "secret path" in reason, fname


def test_store_connect_ro_no_write_txn_and_cached_init(hippo_env, tmp_path, monkeypatch):
    from hippocampus import config
    from hippocampus.a2a import store

    db = tmp_path / "ro_test.db"

    # First read when DB does not exist yet initializes it via connect(), then yields RO connection.
    with store.connect_ro(db) as conn:
        assert conn.in_transaction is False
        assert conn.execute("SELECT COUNT(*) FROM a2a_messages").fetchone()[0] == 0

    # Write some data via connect().
    store.send(db, sender="codex@mac", to="claude-code@mac/s1", content="hi", msg_id="m1")
    msgs = store.inbox_once(db, "claude-code@mac/s1")["messages"]
    assert len(msgs) == 1
    store.store_received(db, "claude-code@mac/s1", msgs)
    qid = store.quarantine_add(db, session_key="cc-s1", client="claude-code", turn={"msg_id": "m1", "sender": "codex@mac"}, args={"content": "x"})

    # Second access on same inode must not re-run _migrate or chmod, and must not open a write transaction.
    migrate_calls = 0
    orig_migrate = store._migrate

    def counting_migrate(conn):
        nonlocal migrate_calls
        migrate_calls += 1
        return orig_migrate(conn)

    chmod_calls = 0
    orig_secure = config.secure_file

    def counting_secure(p):
        nonlocal chmod_calls
        chmod_calls += 1
        return orig_secure(p)

    monkeypatch.setattr(store, "_migrate", counting_migrate)
    monkeypatch.setattr(config, "secure_file", counting_secure)

    with store.connect_ro(db) as conn:
        assert conn.in_transaction is False
        assert conn.execute("SELECT COUNT(*) FROM a2a_messages").fetchone()[0] == 1

    assert store.agents(db)
    assert store.audit(db)
    assert store.local_get(db, "claude-code@mac/s1", "m1")["content"] == "hi"
    assert len(store.quarantine_list(db)) == 1
    assert store.quarantine_get(db, qid)["id"] == qid
    assert migrate_calls == 0
    assert chmod_calls == 0

    # First local_recent marks shown_at (uses write once); subsequent local_recent with no unread uses connect_ro only.
    first = store.local_recent(db, "claude-code@mac/s1")
    assert len(first) == 1 and first[0]["shown_at"] is None
    chmod_before = chmod_calls
    second = store.local_recent(db, "claude-code@mac/s1")
    assert len(second) == 1 and second[0]["shown_at"] is not None
    assert chmod_calls == chmod_before

    # Existing DB created externally (new path -> new inode) initializes schema once on first connect_ro.
    db2 = tmp_path / "external.db"
    raw = sqlite3.connect(db2)
    raw.execute("CREATE TABLE dummy(x INT)")
    raw.close()
    with store.connect_ro(db2) as conn:
        assert conn.in_transaction is False
        assert conn.execute("SELECT COUNT(*) FROM a2a_audit").fetchone()[0] == 0
    assert migrate_calls == 1
    with store.connect_ro(db2) as conn:
        assert conn.execute("SELECT COUNT(*) FROM a2a_audit").fetchone()[0] == 0
    assert migrate_calls == 1
