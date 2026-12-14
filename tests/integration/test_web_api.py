"""Integration tests for the web UI backend API."""

from __future__ import annotations

import pytest


fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient


@pytest.fixture
def web_client(hippo_env, monkeypatch):
    monkeypatch.setenv("HIPPOCAMPUS_CLIENT", "pytest")
    from hippocampus.web.server import create_app, CSRF_TOKEN

    app = create_app()
    client = TestClient(app)
    yield client, CSRF_TOKEN


def _hdr(token):
    return {"X-Hippo-Token": token}


def test_csrf_is_open(web_client):
    client, _ = web_client
    r = client.get("/api/csrf")
    assert r.status_code == 200
    assert r.json()["token"]


def test_get_stats_is_open(web_client):
    client, _ = web_client
    r = client.get("/api/stats")
    assert r.status_code == 200
    assert "total_fragments" in r.json()


def test_get_health_is_open(web_client):
    client, _ = web_client
    r = client.get("/api/health")
    assert r.status_code == 200
    payload = r.json()
    assert "sessions" in payload
    assert "mirror" in payload


def test_mutation_requires_token(web_client):
    client, token = web_client
    # Missing header → 403
    r = client.post("/api/fragments", json={"content": "hello"})
    assert r.status_code == 403
    # With header → 200
    r = client.post("/api/fragments", json={"content": "hello"}, headers=_hdr(token))
    assert r.status_code == 200
    assert r.json()["stored"] is True


def test_crud_roundtrip(web_client):
    client, token = web_client
    r = client.post("/api/fragments", json={"content": "roundtrip", "tags": ["t"]}, headers=_hdr(token))
    fid = r.json()["fragment"]["id"]

    r = client.get(f"/api/fragments/{fid}")
    assert r.status_code == 200 and r.json()["fragment"]["id"] == fid

    r = client.post(f"/api/fragments/{fid}/pin", headers=_hdr(token))
    assert r.json()["fragment"]["pinned"] is True

    r = client.post(f"/api/fragments/{fid}/forget", json={"reason": "test"}, headers=_hdr(token))
    assert r.json()["found"] is True

    r = client.delete(f"/api/fragments/{fid}", headers=_hdr(token))
    assert r.json()["deleted"] is True
    assert client.get(f"/api/fragments/{fid}").status_code == 404


def test_recall_endpoint(web_client):
    client, token = web_client
    client.post("/api/fragments", json={"content": "kafka retries idempotent"}, headers=_hdr(token))
    r = client.post("/api/recall", json={"query": "kafka", "limit": 3}, headers=_hdr(token))
    assert r.status_code == 200
    assert r.json()["count"] >= 1


def test_graph_endpoint_filters_nodes_and_edges(web_client):
    client, token = web_client
    from hippocampus.storage import associations

    first = client.post(
        "/api/fragments",
        json={"content": "first", "summary": "First", "tags": ["graph"], "pinned": True},
        headers=_hdr(token),
    ).json()["fragment"]
    second = client.post(
        "/api/fragments",
        json={"content": "second", "summary": "Second", "tags": ["graph"]},
        headers=_hdr(token),
    ).json()["fragment"]
    third = client.post(
        "/api/fragments",
        json={"content": "third", "summary": "Third", "tags": ["other"]},
        headers=_hdr(token),
    ).json()["fragment"]
    associations.strengthen(first["id"], second["id"], weight_delta=5)
    associations.strengthen(second["id"], third["id"], weight_delta=2)

    payload = client.get("/api/graph").json()
    assert payload["counts"] == {"nodes": 3, "edges": 1, "connected": 2, "isolated": 1}
    assert payload["edges"][0]["weight"] == 5

    tagged = client.get("/api/graph?tag=graph&min_weight=1").json()
    assert {node["id"] for node in tagged["nodes"]} == {first["id"], second["id"]}
    assert tagged["counts"]["edges"] == 1

    pinned = client.get("/api/graph?pinned_only=true").json()
    assert [node["id"] for node in pinned["nodes"]] == [first["id"]]
    assert pinned["counts"]["isolated"] == 1


def test_progress_endpoints(web_client):
    client, token = web_client
    r = client.post("/api/progress", json={"kind": "goal", "content": "ship web ui", "client": "devin"}, headers=_hdr(token))
    assert r.json()["logged"] is True

    r = client.get("/api/progress?client=devin")
    assert r.status_code == 200
    assert r.json()["count"] == 1

    r = client.post("/api/progress/undo", json={"client": "devin"}, headers=_hdr(token))
    assert r.json()["undone"] is True


def test_config_and_settings(web_client):
    client, token = web_client
    r = client.get("/api/config")
    assert r.status_code == 200
    assert "working_block_mode" in r.json()["settings"]

    r = client.post("/api/config", json={"key": "working_block_mode", "value": "shared"}, headers=_hdr(token))
    assert r.json()["settings"]["working_block_mode"] == "shared"


def test_request_validation_and_size_limits(web_client):
    client, token = web_client

    empty = client.post("/api/fragments", json={"content": ""}, headers=_hdr(token))
    oversized_limit = client.post(
        "/api/recall",
        json={"query": "valid", "limit": 500},
        headers=_hdr(token),
    )
    unknown_setting = client.post(
        "/api/config",
        json={"key": "not_a_setting", "value": "x"},
        headers=_hdr(token),
    )
    oversized_body = client.post(
        "/api/fragments",
        content=b"{}",
        headers={**_hdr(token), "Content-Length": "1000001"},
    )

    assert empty.status_code == 422
    assert oversized_limit.status_code == 422
    assert unknown_setting.status_code == 422
    assert oversized_body.status_code == 413


def test_web_host_must_be_loopback(hippo_env):
    from hippocampus.web.server import _is_loopback_host

    assert _is_loopback_host("127.0.0.1")
    assert _is_loopback_host("::1")
    assert _is_loopback_host("localhost")
    assert not _is_loopback_host("0.0.0.0")
    assert not _is_loopback_host("192.168.1.10")


def test_host_header_rebinding_protection(web_client):
    client, _ = web_client

    assert client.get("/api/stats", headers={"Host": "evil.com"}).status_code == 403
    assert client.get("/api/stats", headers={"Host": "evil.com:7878"}).status_code == 403
    assert client.get("/api/stats", headers={"Host": "evil.com@localhost"}).status_code == 403
    assert client.get("/api/stats", headers={"Host": "localhost:7878"}).status_code == 200
    assert client.get("/api/stats", headers={"Host": "127.0.0.1:7878"}).status_code == 200
    assert client.get("/api/stats", headers={"Host": "[::1]:7878"}).status_code == 200


def test_origin_header_blocks_cross_origin_mutations(web_client):
    client, token = web_client

    evil = client.post(
        "/api/fragments",
        json={"content": "evil"},
        headers={**_hdr(token), "Origin": "https://evil.com"},
    )
    null_origin = client.post(
        "/api/fragments",
        json={"content": "evil"},
        headers={**_hdr(token), "Origin": "null"},
    )
    cross_port = client.post(
        "/api/fragments",
        json={"content": "evil"},
        headers={**_hdr(token), "Host": "127.0.0.1:7878", "Origin": "http://localhost:3000"},
    )
    same_origin = client.post(
        "/api/fragments",
        json={"content": "good"},
        headers={**_hdr(token), "Host": "localhost:7878", "Origin": "http://localhost:7878"},
    )
    assert evil.status_code == 403
    assert null_origin.status_code == 403
    assert cross_port.status_code == 403
    assert same_origin.status_code == 200


def test_restricted_config_keys_return_403(web_client):
    client, token = web_client

    for key in ("sync_token", "a2a_peer_policy", "a2a_enabled", "sync_url", "sync_e2e_key"):
        r = client.post(
            "/api/config",
            json={"key": key, "value": "x"},
            headers=_hdr(token),
        )
        assert r.status_code == 403, f"expected 403 for {key}, got {r.status_code}"


def test_chunked_oversized_body_returns_413(web_client):
    client, token = web_client

    def chunks():
        yield b'{"content": "'
        yield b"a" * 1_000_050
        yield b'"}'

    r = client.post("/api/fragments", content=chunks(), headers=_hdr(token))
    assert r.status_code == 413


def test_security_headers_present(web_client):
    client, _ = web_client
    r = client.get("/api/stats")
    assert r.status_code == 200
    assert r.headers.get("X-Frame-Options") == "DENY"
    csp = r.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "connect-src 'self'" in csp


def test_index_html_triage_tab_and_safe_settings(web_client):
    client, _ = web_client
    r = client.get("/")
    r_css = client.get("/static/app.css")
    r_js = client.get("/static/app.js")
    assert r.status_code == 200
    assert r_css.status_code == 200
    assert r_js.status_code == 200

    html = r.text
    js = r_js.text
    assert "/static/app.css" in html
    assert "/static/app.js" in html
    assert 'type="button"' in html
    assert "onclick=" not in html

    for needle in ("'triage'", "'review'", "'wiki'", "'a2a'", 'type="button"', "showError(", "JSON.stringify"):
        assert needle in js, f"missing {needle!r} in app.js"
    assert "onclick=" not in js
    assert "#graph-canvas" in r_css.text


def test_fragments_pagination(web_client):
    client, token = web_client
    ids = []
    for idx in range(3):
        res = client.post(
            "/api/fragments",
            json={"content": f"paginated item {idx}", "summary": f"Item {idx}"},
            headers=_hdr(token),
        )
        assert res.status_code == 200
        ids.append(res.json()["fragment"]["id"])

    page0 = client.get("/api/fragments?offset=0&limit=1").json()
    page1 = client.get("/api/fragments?offset=1&limit=1").json()
    empty = client.get("/api/fragments?offset=5&limit=2").json()

    assert page0["total"] == 3
    assert page0["offset"] == 0
    assert page0["limit"] == 1
    assert page0["count"] == 1
    assert len(page0["fragments"]) == 1

    assert page1["total"] == 3
    assert page1["offset"] == 1
    assert page1["limit"] == 1
    assert page1["count"] == 1
    assert page1["fragments"][0]["id"] != page0["fragments"][0]["id"]
    assert {page0["fragments"][0]["id"], page1["fragments"][0]["id"]}.issubset(set(ids))

    assert empty["total"] == 3
    assert empty["count"] == 0
    assert empty["fragments"] == []


def test_fragment_patch_and_supersede(web_client):
    client, token = web_client
    f1 = client.post(
        "/api/fragments",
        json={"content": "old content", "summary": "Old", "tags": ["legacy", "keep"]},
        headers=_hdr(token),
    ).json()["fragment"]
    f2 = client.post(
        "/api/fragments",
        json={"content": "replacement content", "summary": "New"},
        headers=_hdr(token),
    ).json()["fragment"]

    # Mutation without CSRF token is rejected.
    assert client.patch(f"/api/fragments/{f1['id']}", json={"summary": "nope"}).status_code == 403

    patched = client.patch(
        f"/api/fragments/{f1['id']}",
        json={
            "summary": "Updated summary",
            "content": "Updated content",
            "tags": ["keep", "fresh"],
            "project": "custom-proj",
        },
        headers=_hdr(token),
    )
    assert patched.status_code == 200
    pf = patched.json()["fragment"]
    assert pf["summary"] == "Updated summary"
    assert pf["content"] == "Updated content"
    assert set(pf["tags"]) == {"keep", "fresh"}
    assert pf["project"] == "custom-proj"

    # Empty tags list clears all tags; null project moves back to global scope.
    cleared = client.patch(
        f"/api/fragments/{f1['id']}",
        json={"tags": [], "project": None},
        headers=_hdr(token),
    )
    assert cleared.status_code == 200
    assert cleared.json()["fragment"]["tags"] == []
    assert cleared.json()["fragment"]["project"] is None

    assert client.patch(
        f"/api/fragments/{f1['id']}", json={"content": "   "}, headers=_hdr(token)
    ).status_code == 422
    assert client.patch(
        "/api/fragments/frag_missing", json={"summary": "x"}, headers=_hdr(token)
    ).status_code == 404

    sup = client.post(
        f"/api/fragments/{f1['id']}/supersede",
        json={"replacement_id": f2["id"]},
        headers=_hdr(token),
    )
    assert sup.status_code == 200
    assert sup.json()["superseded"]["superseded_by"] == f2["id"]

    assert client.post(
        f"/api/fragments/{f1['id']}/supersede",
        json={"replacement_id": f2["id"]},
        headers=_hdr(token),
    ).status_code == 400
    assert client.post(
        f"/api/fragments/{f2['id']}/supersede",
        json={"replacement_id": "frag_missing"},
        headers=_hdr(token),
    ).status_code == 404


def test_review_queue_approve_reject_and_radar(web_client):
    client, token = web_client
    from hippocampus.embeddings import store as emb_store
    from hippocampus.storage import fragments as frag_store

    cand_approve = frag_store.create(
        content="candidate to approve",
        summary="Approve me",
        source_type="auto-remembered",
        tags=["review"],
    )
    cand_reject = frag_store.create(
        content="candidate to reject",
        summary="Reject me",
        source_type="auto-remembered",
        tags=["review"],
    )
    assert cand_approve is not None and cand_reject is not None

    listing = client.get("/api/review")
    assert listing.status_code == 200
    by_id = {item["id"]: item for item in listing.json()["candidates"]}
    assert cand_approve.id in by_id and cand_reject.id in by_id
    assert "review_neighbors" in by_id[cand_approve.id]

    ok = client.post(f"/api/review/{cand_approve.id}/approve", headers=_hdr(token))
    assert ok.status_code == 200
    assert ok.json()["approved"] is True
    assert ok.json()["fragment"]["review_state"] == "approved"

    rej = client.post(f"/api/review/{cand_reject.id}/reject", headers=_hdr(token))
    assert rej.status_code == 200
    assert rej.json()["rejected"] is True
    assert rej.json()["deleted"] is True
    assert client.get(f"/api/fragments/{cand_reject.id}").status_code == 404

    assert client.post("/api/review/frag_missing/approve", headers=_hdr(token)).status_code == 404
    assert client.post("/api/review/frag_missing/reject", headers=_hdr(token)).status_code == 404

    # Real maintenance.radar() integration with band contradictions + high_hurt.
    a = frag_store.create("Use Postgres", summary="use postgres", project="radar-p")
    b = frag_store.create("Use Redis", summary="use redis", project="radar-p")
    hurt = frag_store.create("Bad endpoint", summary="bad endpoint", project="radar-p")
    assert a is not None and b is not None and hurt is not None
    frag_store.update_fields(hurt.id, hurt_delta=2)
    emb_store.put_many([
        (a.id, [1.0, 0.0], "stub"),
        (b.id, [0.85, 0.5267827], "stub"),
    ])

    radar_res = client.get("/api/radar?low=0.80&high=0.95&limit=10")
    assert radar_res.status_code == 200
    body = radar_res.json()
    assert body["counts"] == {"contradictions": 1, "high_hurt": 1}
    assert {body["contradictions"][0]["fragment_a"], body["contradictions"][0]["fragment_b"]} == {a.id, b.id}
    assert body["high_hurt"][0]["id"] == hurt.id
    assert client.get("/api/radar?low=0.95&high=0.70").status_code == 422


def test_a2a_console_endpoints(web_client, monkeypatch):
    client, token = web_client
    from hippocampus.a2a import client as a2a_client, store as a2a_store

    db = a2a_store.db_path()
    turn = {"msg_id": "msg_1", "sender": "codex@peer"}
    q_approve = a2a_store.quarantine_add(
        db,
        session_key="sess_1",
        client="pytest",
        turn=turn,
        args={"content": "approved quarantined memory", "summary": "Q approve", "tags": ["a2a"]},
    )
    q_reject = a2a_store.quarantine_add(
        db,
        session_key="sess_1",
        client="pytest",
        turn=turn,
        args={"content": "rejected quarantined memory", "summary": "Q reject"},
    )

    status = client.get("/api/a2a/status")
    assert status.status_code == 200
    data = status.json()
    assert data["paused"] is False
    assert {q["id"] for q in data["quarantine"]} == {q_approve, q_reject}
    assert isinstance(data["policy"], dict)
    assert isinstance(data["audit"], list)
    assert isinstance(data["agents"], list)

    assert client.post("/api/a2a/pause", headers=_hdr(token)).json()["paused"] is True
    assert client.get("/api/a2a/status").json()["paused"] is True
    assert client.post("/api/a2a/resume", headers=_hdr(token)).json()["paused"] is False
    assert client.get("/api/a2a/status").json()["paused"] is False

    app_res = client.post(f"/api/a2a/quarantine/{q_approve}/approve", headers=_hdr(token))
    assert app_res.status_code == 200
    assert app_res.json()["approved"] is True
    assert app_res.json()["stored"] is True
    fid = app_res.json()["fragment"]["id"]
    assert client.get(f"/api/fragments/{fid}").status_code == 200

    rej_res = client.post(f"/api/a2a/quarantine/{q_reject}/reject", headers=_hdr(token))
    assert rej_res.status_code == 200
    assert rej_res.json()["rejected"] is True
    assert client.get("/api/a2a/status").json()["quarantine"] == []
    assert client.post(f"/api/a2a/quarantine/{q_reject}/reject", headers=_hdr(token)).status_code == 404
    assert client.post(f"/api/a2a/quarantine/{q_reject}/approve", headers=_hdr(token)).status_code == 404

    # Hub unreachable while fetching agents must not break /api/a2a/status.
    def broken_agents(self):
        raise a2a_store.A2AError(502, "hub down")

    monkeypatch.setattr(a2a_client.Mailbox, "agents", broken_agents)
    degraded = client.get("/api/a2a/status")
    assert degraded.status_code == 200
    assert degraded.json()["agents"] == []


def test_wiki_browser_endpoints(web_client):
    client, token = web_client
    from hippocampus.mcp import tools
    from hippocampus.wiki import storage as wiki_storage

    init_out = tools.wiki_init(project="demo-wiki", title="Demo Wiki")
    proj_id = init_out["project"]["id"]
    created_page = wiki_storage.upsert_page(
        proj_id,
        page_type="concept",
        title="Caching Strategy",
        markdown="# Caching Strategy\n\nUse redis for hot keys.",
        frontmatter={
            "title": "Caching Strategy",
            "type": "concept",
            "status": "current",
            "sources": [],
            "tags": ["cache"],
        },
        status="current",
    )

    projs = client.get("/api/wiki/projects")
    assert projs.status_code == 200
    assert any(p["project_key"] == "demo-wiki" for p in projs.json()["projects"])

    pages = client.get("/api/wiki/pages?project=demo-wiki")
    assert pages.status_code == 200
    assert any(pg["path"] == created_page.path for pg in pages.json()["pages"])

    page_by_path = client.get(f"/api/wiki/page?project=demo-wiki&page={created_page.path}")
    assert page_by_path.status_code == 200
    assert "Use redis for hot keys." in page_by_path.json()["page"]["markdown"]

    page_by_id = client.get(f"/api/wiki/page?project=demo-wiki&page={created_page.id}")
    assert page_by_id.status_code == 200
    assert page_by_id.json()["page"]["path"] == created_page.path

    assert client.get("/api/wiki/page?project=demo-wiki&page=missing.md").status_code == 404
    assert client.get("/api/wiki/pages?project=unknown-wiki").status_code == 404

    q = client.post(
        "/api/wiki/query",
        json={"question": "redis", "project": "demo-wiki", "limit": 5},
        headers=_hdr(token),
    )
    assert q.status_code == 200
    assert q.json()["ok"] is True
    assert q.json()["count"] >= 1

    lint = client.get("/api/wiki/lint?project=demo-wiki")
    assert lint.status_code == 200
    assert "issues" in lint.json()


def test_working_clients_handoff_and_transcript(web_client):
    client, token = web_client
    from hippocampus import config
    from hippocampus.mcp import tools

    clients_res = client.get("/api/clients")
    assert clients_res.status_code == 200
    names = clients_res.json()["clients"]
    assert {"devin", "claude-code", "codex"}.issubset(set(names))

    assert (
        client.post(
            "/api/progress",
            json={"kind": "goal", "content": "complete phase 4c", "client": "devin"},
            headers=_hdr(token),
        ).status_code
        == 200
    )
    config.set_setting("transcript_capture_enabled", True)
    logged = tools.log_transcript(role="user", content="check transcript viewer", client="devin")
    assert logged["logged"] is True

    handoff = client.get("/api/handoff?client=devin")
    assert handoff.status_code == 200
    assert handoff.json()["exists"] is True
    assert "complete phase 4c" in handoff.json()["content"]

    transcript = client.get("/api/transcript?client=devin&limit=50")
    assert transcript.status_code == 200
    assert transcript.json()["count"] >= 1
    assert transcript.json()["entries"][0]["content"] == "check transcript viewer"
