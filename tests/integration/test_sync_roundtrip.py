"""V11 Phase 3 — two devices converge through an in-process sync server."""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

TOKEN = "test-token"


class Device:
    """Swap config paths so one process can act as two devices."""

    def __init__(self, name, tmp_path, monkeypatch):
        from hippocampus import config
        from hippocampus.storage import db

        self.name = name
        self.home = tmp_path / name
        self.home.mkdir()
        self.db = self.home / "hippocampus.db"
        self.mp = monkeypatch
        self._cfg = config
        db.init_db(self.db)

    def __enter__(self):
        self.mp.setattr(self._cfg, "HIPPOCAMPUS_HOME", self.home)
        self.mp.setattr(self._cfg, "DB_PATH", self.db)
        self.mp.setattr(self._cfg, "_CONFIG_FILE", self.home / "config.json")
        self.mp.setattr(self._cfg, "SESSION_POINTER_DIR", self.home / "sessions")
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def server(tmp_path):
    from hippocampus.sync import server as sync_server

    app = sync_server.create_app(token=TOKEN, db_path=tmp_path / "server" / "sync.db")
    client = TestClient(app)

    def transport(method, path, body):
        headers = {"Authorization": f"Bearer {TOKEN}"}
        r = client.request(method, path, json=body, headers=headers)
        if r.status_code >= 400:
            from hippocampus.sync.client import SyncError
            raise SyncError(f"HTTP {r.status_code}")
        return r.json()

    return client, transport


def test_health_reports_device_lag(hippo_env, tmp_path, monkeypatch, server):
    client, transport = server
    from hippocampus.sync import client as sync
    from hippocampus.storage import fragments as F

    a = Device("a", tmp_path, monkeypatch)
    with a:
        F.create("x", summary="x")
        sync.sync(transport)
        dev = sync.device_id()
    unauth = client.get("/v1/health").json()
    assert unauth["ok"] is True
    assert "device_status" not in unauth
    status = client.get("/v1/health", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    row = next(d for d in status["device_status"] if d["device"] == dev)
    assert row["last_push_at"] and row["last_pull_at"] and row["behind"] == 0


def test_server_requires_token(server):
    client, _ = server
    r = client.get("/v1/health")
    assert r.status_code == 200
    assert "device_status" not in r.json()
    assert client.get("/v1/pull?since=0&device=x").status_code == 401
    assert client.post("/v1/push", json={"device": "x", "ops": []}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/openapi.json").status_code == 404


def test_two_devices_converge(hippo_env, tmp_path, monkeypatch, server):
    _, transport = server
    from hippocampus.sync import client as sync
    from hippocampus.storage import fragments as F, associations
    from hippocampus import projects

    a = Device("a", tmp_path, monkeypatch)
    b = Device("b", tmp_path, monkeypatch)

    with a:
        projects.save({"acme": {"remotes": ["gitlab.com/x/*"], "paths": [], "aliases": []}})
        fa = F.create("kafka consumers are idempotent", summary="kafka", tags=["acme"], project="acme")
        fb = F.create("global rule", summary="rule")
        associations.strengthen(fa.id, fb.id)
        out = sync.sync(transport)
        assert out["ok"] and out["push"]["pushed"] >= 3

    with b:
        out = sync.sync(transport)
        assert out["pull"]["fragments"] == 2 and out["pull"]["associations"] == 1 and out["pull"]["config"] == 1
        got = F.get(fa.id)
        assert got.content == "kafka consumers are idempotent" and got.project == "acme" and got.tags == ["acme"]
        assert projects.load()["acme"]["remotes"] == ["gitlab.com/x/*"]
        # B pins and boosts, then deletes the global rule.
        F.update_fields(fa.id, pinned=True, accessed_delta=4)
        F.delete(fb.id)
        sync.sync(transport)

    with a:
        out = sync.sync(transport)
        assert out["pull"]["deleted"] == 1 and F.get(fb.id) is None
        got = F.get(fa.id)
        assert got.pinned is True and got.accessed == 4
        # Idempotent: syncing again changes nothing.
        again = sync.sync(transport)
        assert again["pull"]["fragments"] == 0 and again["pull"]["deleted"] == 0
        # A local edit newer than a remote tombstone survives.
        fc = F.create("keep me", summary="keep")
        sync.sync(transport)

    with b:
        sync.sync(transport)
        assert F.get(fc.id) is not None
        F.delete(fc.id)
        sync.sync(transport)

    with a:
        F.update_fields(fc.id, content="edited after delete")
        out = sync.sync(transport)
        assert out["pull"]["deleted"] == 0 and F.get(fc.id).content == "edited after delete"
        st = sync.status()
        assert st["last_ok_at"] and st["last_error"] is None


def test_offline_push_is_quiet_and_recorded(hippo_env):
    from hippocampus.sync import client as sync
    from hippocampus.sync.client import SyncError

    def down(method, path, body):
        raise SyncError("connection refused")

    out = sync.sync(down, quiet=True)
    assert out["ok"] is False
    assert "connection refused" in (sync.status()["last_error"] or "")
    with pytest.raises(SyncError):
        sync.sync(down)


def test_embedding_only_change_syncs_and_no_echo(hippo_env, tmp_path, monkeypatch, server):
    _, transport = server
    from hippocampus.sync import client as sync
    from hippocampus.storage import fragments as F, associations
    from hippocampus.embeddings import store

    model = "BAAI/bge-small-en-v1.5"
    monkeypatch.setenv("HIPPO_EMBEDDING_MODEL", model)
    a = Device("a", tmp_path, monkeypatch)
    b = Device("b", tmp_path, monkeypatch)

    with a:
        f1 = F.create("one", summary="one")
        f2 = F.create("two", summary="two")
        associations.strengthen(f1.id, f2.id)
        sync.sync(transport)
        # reindex after the push: only the embedding changes
        store.put(f1.id, [1.0, 0.0, 0.0], model=model)
        out = sync.sync(transport)
        assert out["push"]["pushed"] == 1

    with b:
        out = sync.sync(transport)
        assert store.get(f1.id) is not None and store.get(f1.id)[0] == [1.0, 0.0, 0.0]
        assert out["pull"]["associations"] == 1
        # nothing B received is echoed back
        again = sync.sync(transport)
        assert again["push"]["pushed"] == 0
        # a real local change on B still travels
        F.update_fields(f2.id, pinned=True)
        assert sync.sync(transport)["push"]["pushed"] == 1

    with a:
        out = sync.sync(transport)
        assert F.get(f2.id).pinned is True
        assert sync.sync(transport)["push"]["pushed"] == 0


def test_association_ops_are_batched(hippo_env, tmp_path, monkeypatch, server):
    client, transport = server
    from hippocampus.sync import client as sync
    from hippocampus.storage import fragments as F, associations

    a = Device("a", tmp_path, monkeypatch)
    with a:
        ids = [F.create(f"f{i}", summary=f"f{i}").id for i in range(12)]
        associations.strengthen_all(ids)  # 66 pairs
        out = sync.sync(transport)
        assert out["push"]["pushed"] == 12 + 1  # 12 fragments + one associations batch
    r = client.get("/v1/pull?since=0&device=other", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    kinds = [op["entity"] for op in r["ops"]]
    assert kinds.count("associations") == 1 and "association" not in kinds
    assert len(next(op for op in r["ops"] if op["entity"] == "associations")["payload"]["pairs"]) == 66


def test_tag_deletion_roundtrip_and_projects_no_echo(hippo_env, tmp_path, monkeypatch, server):
    _, transport = server
    from hippocampus import projects
    from hippocampus.storage import fragments as F
    from hippocampus.sync import client as sync

    a = Device("a", tmp_path, monkeypatch)
    b = Device("b", tmp_path, monkeypatch)

    with a:
        projects.save({"acme": {"remotes": ["gitlab.com/x/*"], "paths": [], "aliases": []}})
        f = F.create("tag delete test", summary="td", tags=["keep", "remove-me"])
        sync.sync(transport)

    with b:
        out = sync.sync(transport)
        assert out["pull"]["config"] == 1
        assert F.get(f.id).tags == ["keep", "remove-me"]
        # Pulling projects.json must not echo it back on subsequent syncs.
        assert sync.sync(transport)["push"]["pushed"] == 0

    with a:
        F.update_fields(f.id, remove_tags=["remove-me"])
        sync.sync(transport)

    with b:
        out = sync.sync(transport)
        assert out["pull"]["fragments"] == 1
        assert F.get(f.id).tags == ["keep"]
        assert sync.sync(transport)["push"]["pushed"] == 0


def test_tombstone_on_unknown_local_fragment_blocks_stale_upsert(hippo_env, tmp_path, monkeypatch, server):
    _, transport = server
    from hippocampus.storage import fragments as F
    from hippocampus.sync import client as sync

    a = Device("a", tmp_path, monkeypatch)
    b = Device("b", tmp_path, monkeypatch)
    c = Device("c", tmp_path, monkeypatch)

    with a:
        f = F.create("ephemeral", summary="eph")
        sync.sync(transport)
        stale_payload = f.to_dict()

    with b:
        sync.sync(transport)
        assert F.get(f.id) is not None
        F.delete(f.id)
        sync.sync(transport)

    # Device C pulls tombstone after A's upsert or even when tombstone arrives on unknown local fragment.
    with c:
        # Simulate C never having seen the upsert (apply only the tombstone directly first).
        deleted_at = "2099-01-01T00:00:00.000000Z"
        res = sync.apply_ops([
            {"entity": "tombstone", "entity_id": f.id, "op": "delete", "payload": {"deleted_at": deleted_at}},
        ])
        assert res["deleted"] == 0 and res["skipped"] == 1
        # A stale upsert from a third device must NOT resurrect the fragment.
        res2 = sync.apply_ops([
            {"entity": "fragment", "entity_id": f.id, "op": "upsert", "payload": stale_payload},
        ])
        assert res2["fragments"] == 0 and res2["skipped"] == 1
        assert F.get(f.id) is None
        # Nor should C echo the pulled tombstone.
        assert sync.collect_ops("") == []


def test_push_rejects_oversized_payload(hippo_env, tmp_path, monkeypatch, server):
    client, _ = server
    from hippocampus.sync import server as sync_server

    monkeypatch.setattr(sync_server, "MAX_PUSH_BYTES", 256)
    r = client.post(
        "/v1/push",
        json={"device": "dev1", "ops": [{"entity": "fragment", "entity_id": "frag_x", "op": "upsert", "payload": {"content": "x" * 500}}]},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r.status_code == 413


def test_per_device_tokens_dual_mode_and_revocation(hippo_env, tmp_path, monkeypatch):
    from hippocampus.sync import server as sync_server

    sync_db = tmp_path / "server" / "sync.db"
    app = sync_server.create_app(token=TOKEN, db_path=sync_db)
    client = TestClient(app)

    tok_a = sync_server.add_device_token(sync_db, "dev-a")
    tok_b = sync_server.add_device_token(sync_db, "dev-b")
    listed = sync_server.list_device_tokens(sync_db)
    assert [d["device"] for d in listed] == ["dev-a", "dev-b"]
    assert all(d["active"] is True and "token_hash" not in d for d in listed)

    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}
    h_shared = {"Authorization": f"Bearer {TOKEN}"}

    # Matching device token succeeds on push, pull, and health.
    op = {"entity": "fragment", "entity_id": "f1", "op": "upsert", "payload": {"id": "f1", "content": "hi"}}
    assert client.post("/v1/push", json={"device": "dev-a", "ops": [op]}, headers=h_a).status_code == 200
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-b"}, headers=h_b).json()["ops"][0]["entity_id"] == "f1"
    health = client.get("/v1/health", headers=h_a).json()
    assert "device_status" in health

    # Mismatched device returns 403 on push and pull.
    assert client.post("/v1/push", json={"device": "dev-b", "ops": []}, headers=h_a).status_code == 403
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-b"}, headers=h_a).status_code == 403

    # Dual-mode default (sync_require_device_tokens=False): legacy shared token still works for any device.
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-c"}, headers=h_shared).status_code == 200
    assert "device_status" in client.get("/v1/health", headers=h_shared).json()

    # Strict mode (sync_require_device_tokens=True): legacy shared token rejected, device tokens accepted.
    monkeypatch.setenv("HIPPO_SYNC_REQUIRE_DEVICE_TOKENS", "1")
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-c"}, headers=h_shared).status_code == 401
    assert client.post("/v1/push", json={"device": "dev-c", "ops": []}, headers=h_shared).status_code == 401
    assert "device_status" not in client.get("/v1/health", headers=h_shared).json()
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-b"}, headers=h_b).status_code == 200
    assert "device_status" in client.get("/v1/health", headers=h_b).json()

    # Revoking device token rejects future requests with 401.
    assert sync_server.revoke_device_token(sync_db, "dev-a") is True
    assert sync_server.revoke_device_token(sync_db, "dev-a") is False
    listed_after = {d["device"]: d for d in sync_server.list_device_tokens(sync_db)}
    assert listed_after["dev-a"]["active"] is False and listed_after["dev-a"]["revoked_at"] is not None
    assert listed_after["dev-b"]["active"] is True
    assert client.post("/v1/push", json={"device": "dev-a", "ops": []}, headers=h_a).status_code == 401
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-a"}, headers=h_a).status_code == 401
    assert "device_status" not in client.get("/v1/health", headers=h_a).json()

    # Rotating/re-issuing reactivates the device with a new token; old token remains invalid.
    tok_a2 = sync_server.add_device_token(sync_db, "dev-a")
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-a"}, headers=h_a).status_code == 401
    assert client.get("/v1/pull", params={"since": 0, "device": "dev-a"}, headers={"Authorization": f"Bearer {tok_a2}"}).status_code == 200


def test_two_devices_e2e_encrypted_roundtrip(hippo_env, tmp_path, monkeypatch):
    from hippocampus import config, projects
    from hippocampus.storage import associations, fragments as F
    from hippocampus.sync import client as sync, crypto, server as sync_server

    sync_db = tmp_path / "server" / "sync.db"
    app = sync_server.create_app(token=TOKEN, db_path=sync_db)
    test_client = TestClient(app)

    def transport(method, path, body):
        headers = {"Authorization": f"Bearer {TOKEN}"}
        r = test_client.request(method, path, json=body, headers=headers)
        if r.status_code >= 400:
            raise sync.SyncError(f"HTTP {r.status_code}")
        return r.json()

    e2e_key = crypto.generate_key()
    a = Device("enc-a", tmp_path, monkeypatch)
    b = Device("enc-b", tmp_path, monkeypatch)
    c = Device("enc-c", tmp_path, monkeypatch)

    with a:
        config.set_setting("sync_e2e_key", e2e_key)
        projects.save({"secretproj": {"remotes": ["gitlab.com/secret/*"], "paths": [], "aliases": []}})
        fa = F.create("top secret kafka credential", summary="secret-kafka", tags=["secret-tag"], project="secretproj")
        fb = F.create("global encrypted rule", summary="enc-rule")
        associations.strengthen(fa.id, fb.id)
        # Local collect_ops() remains plaintext for status/local callers.
        local_ops = sync.collect_ops("")
        assert any(op["payload"].get("content") == "top secret kafka credential" for op in local_ops)

        out = sync.sync(transport)
        assert out["ok"] and out["push"]["pushed"] >= 3

    # Verify the server's ops table holds only _e2e ciphertext and zero plaintext secrets.
    with sync_server._connect(sync_db) as sconn:
        rows = sconn.execute("SELECT entity, payload FROM ops").fetchall()
    assert len(rows) >= 3
    for row in rows:
        raw_payload = row["payload"]
        assert "top secret kafka credential" not in raw_payload
        assert "secret-kafka" not in raw_payload
        assert "global encrypted rule" not in raw_payload
        assert "secretproj" not in raw_payload
        assert '"_e2e": "aes256gcm-v1"' in raw_payload or '"_e2e":"aes256gcm-v1"' in raw_payload

    # Device C without a key (or with wrong key) must fail loudly on pull.
    with c:
        with pytest.raises(sync.SyncError, match="decrypt"):
            sync.pull(transport)
        config.set_setting("sync_e2e_key", crypto.generate_key())
        with pytest.raises(sync.SyncError, match="decrypt"):
            sync.pull(transport)

    # Device B with the shared key decrypts and converges.
    with b:
        config.set_setting("sync_e2e_key", e2e_key)
        out_b = sync.sync(transport)
        assert out_b["ok"]
        assert out_b["pull"]["fragments"] == 2
        assert out_b["pull"]["associations"] == 1
        assert out_b["pull"]["config"] == 1
        got = F.get(fa.id)
        assert got is not None
        assert got.content == "top secret kafka credential"
        assert got.project == "secretproj"
        assert got.tags == ["secret-tag"]
        assert projects.load()["secretproj"]["remotes"] == ["gitlab.com/secret/*"]

        # Mutate + delete on B and confirm encrypted roundtrip back to A.
        F.update_fields(fa.id, pinned=True)
        F.delete(fb.id)
        sync.sync(transport)

    with a:
        out_a = sync.sync(transport)
        assert out_a["pull"]["deleted"] == 1
        assert F.get(fb.id) is None
        assert F.get(fa.id).pinned is True
