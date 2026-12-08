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
    assert r.status_code == 200
    html = r.text
    assert "'triage'" in html
    assert 'type="button"' in html
    assert "showError(" in html
    assert "JSON.stringify" in html
    for unsafe in ('onclick="openFragment', 'onclick="triageAct', 'onclick="saveSetting', 'onclick="togglePin'):
        assert unsafe not in html
