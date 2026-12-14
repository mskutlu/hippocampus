"""Unit tests for Phase 4 Workstream 4B: Wiki CRUD, semantic wiki_query, bridge, and CLI."""

from __future__ import annotations

import json
from typing import Sequence


def _parse_json(output: str) -> dict:
    idx = output.find("{")
    assert idx >= 0, output
    return json.loads(output[idx:])


class _FakeEmbeddingProvider:
    model = "fake-embed"
    dim = 3

    def __init__(self, mapping: dict[str, list[float]], *, fail: bool = False) -> None:
        self._mapping = mapping
        self._fail = fail

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._fail:
            raise RuntimeError("embedding backend down")
        out: list[list[float]] = []
        for text in texts:
            lower = text.lower()
            vec = [0.0, 0.0, 1.0]
            for needle, candidate in self._mapping.items():
                if needle.lower() in lower:
                    vec = list(candidate)
                    break
            out.append(vec)
        return out


def test_storage_resolve_and_delete_page(hippo_env):
    from hippocampus.storage.db import get_ro_conn
    from hippocampus.wiki import storage

    project = storage.create_project("demo", "Demo", None, None)
    src, _ = storage.create_source(
        project.id,
        title="Spec",
        source_type="markdown",
        source_ref="/tmp/spec.md",
        content_hash="spec-hash",
    )
    page = storage.upsert_page(
        project.id,
        page_type="concept",
        title="Durable Memory",
        markdown="# Durable Memory\n\nLinks to [[wiki/topics/Overview]].\n",
        source_ids=[src.id],
    )

    assert storage.get_page(project.id, page.id).id == page.id
    assert storage.resolve_page(project.id, page.id).id == page.id
    assert storage.resolve_page(project.id, page.path).id == page.id
    assert storage.resolve_page(project.id, "durable memory").id == page.id
    assert storage.resolve_page(project.id, "CONCEPT:durable-memory").id == page.id
    assert storage.resolve_page(project.id, "durable-memory").id == page.id
    assert storage.resolve_page(project.id, "") is None
    assert storage.resolve_page(project.id, "missing") is None

    deleted = storage.delete_page(project.id, "durable memory")
    assert deleted is not None
    assert deleted.id == page.id
    assert storage.get_page(project.id, page.id) is None
    assert storage.delete_page(project.id, page.id) is None

    with get_ro_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM wiki_page_sources WHERE page_id = ?", (page.id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM wiki_links WHERE page_id = ?", (page.id,)).fetchone()[0] == 0


def test_wiki_crud_mcp_tools(hippo_env):
    from hippocampus.mcp import tools
    from hippocampus.wiki import storage

    blocked = tools.wiki_get_page("anything", project="demo")
    assert blocked["blocked"] is True
    assert blocked["reason"] == "wiki_not_initialized"

    tools.wiki_init(project="demo", materialize=True)
    filed = tools.wiki_file_answer(
        title="SQLite Architecture",
        markdown="# SQLite Architecture\n\nInitial draft.\n",
        project="demo",
    )
    page_id = filed["page"]["id"]

    fetched = tools.wiki_get_page("sqlite architecture", project="demo")
    assert fetched["ok"] is True
    assert fetched["found"] is True
    assert fetched["page"]["id"] == page_id
    assert "Initial draft" in fetched["markdown"]

    missing = tools.wiki_get_page("does-not-exist", project="demo")
    assert missing["ok"] is False
    assert missing["found"] is False
    assert missing["reason"] == "page_not_found"

    updated = tools.wiki_update_page(
        page=page_id,
        markdown="# Storage Architecture\n\nUpdated with WAL details.\n",
        title="Storage Architecture",
        status="current",
        project="demo",
        materialize=True,
    )
    assert updated["ok"] is True
    assert updated["page"]["id"] == page_id
    assert updated["page"]["title"] == "Storage Architecture"
    assert updated["page"]["status"] == "current"
    assert "WAL details" in updated["page"]["markdown"]
    assert updated["materialized"] is True

    by_new_title = tools.wiki_get_page("storage architecture", project="demo")
    assert by_new_title["ok"] is True
    assert by_new_title["page"]["id"] == page_id

    # FTS index stays synced on update
    proj = storage.get_project_by_key("demo")
    assert any(p.id == page_id for p in storage.search_pages(proj.id, "WAL", limit=5))

    deleted = tools.wiki_delete_page("storage architecture", project="demo")
    assert deleted["ok"] is True
    assert deleted["deleted"] is True
    assert deleted["page"]["id"] == page_id

    after_delete = tools.wiki_get_page(page_id, project="demo")
    assert after_delete["found"] is False

    delete_again = tools.wiki_delete_page(page_id, project="demo")
    assert delete_again["deleted"] is False
    assert delete_again["found"] is False


def test_wiki_query_semantic_rrf_and_fallback(hippo_env):
    from hippocampus import config, embeddings
    from hippocampus.mcp import tools
    from hippocampus.wiki import storage

    tools.wiki_init(project="demo")
    proj = storage.get_project_by_key("demo")

    sem_page = storage.upsert_page(
        proj.id,
        page_type="concept",
        title="Token Rotation",
        markdown="Rotate bearer credentials every thirty days using short TTLs.",
        status="current",
    )
    fts_page = storage.upsert_page(
        proj.id,
        page_type="topic",
        title="Authentication Notes",
        markdown="Authentication gateway checklist and authentication header parsing.",
        status="current",
    )

    provider = _FakeEmbeddingProvider(
        {
            "gateway checklist": [0.0, 1.0, 0.0],
            "authentication": [1.0, 0.0, 0.0],
            "credential rotation": [1.0, 0.0, 0.0],
            "bearer credentials": [1.0, 0.0, 0.0],
        }
    )

    try:
        embeddings.set_provider(provider)
        config.set_setting("semantic_weight", 0.9)
        res = tools.wiki_query("authentication", project="demo", limit=5)
        assert res["ok"] is True
        assert res["semantic_available"] is True
        assert res["pages"][0]["id"] == sem_page.id
        assert {p["id"] for p in res["pages"]} >= {sem_page.id, fts_page.id}

        config.set_setting("semantic_weight", 0.1)
        res_fts_heavy = tools.wiki_query("authentication", project="demo", limit=5)
        assert res_fts_heavy["pages"][0]["id"] == fts_page.id

        # Pure semantic match when question shares zero keywords with page text
        sem_only = tools.wiki_query("credential rotation", project="demo", limit=5)
        assert sem_only["semantic_available"] is True
        assert sem_only["pages"][0]["id"] == sem_page.id

        # Provider error falls back cleanly to pure FTS
        embeddings.set_provider(_FakeEmbeddingProvider({}, fail=True))
        fallback = tools.wiki_query("authentication", project="demo", limit=5)
        assert fallback["ok"] is True
        assert fallback["semantic_available"] is False
        assert fallback["pages"][0]["id"] == fts_page.id
    finally:
        embeddings.reset_provider()

    # Disabled embeddings fall back to pure FTS / list_pages
    disabled_res = tools.wiki_query("authentication", project="demo", limit=5)
    assert disabled_res["ok"] is True
    assert disabled_res["semantic_available"] is False
    assert disabled_res["pages"][0]["id"] == fts_page.id


def test_wiki_bridge_sync_fragments_both_directions(hippo_env, tmp_path):
    from hippocampus.mcp import tools
    from hippocampus.storage import fragments as frag_store
    from hippocampus.wiki import bridge, storage

    blocked = bridge.sync_fragments(project="demo")
    assert blocked["blocked"] is True

    tools.wiki_init(project="demo")
    proj = storage.get_project_by_key("demo")

    # Create an ingested source (produces source + "Ingested Sources" topic page, both skipped)
    raw = tmp_path / "notes.md"
    raw.write_text("Raw ingest content.\n", encoding="utf-8")
    tools.wiki_ingest(str(raw), project="demo")

    # Create curated pages + skipped pages (empty, superseded)
    p1 = storage.upsert_page(
        proj.id,
        page_type="concept",
        title="WAL Locking",
        markdown="# WAL Locking\n\nAlways wrap writes in BEGIN IMMEDIATE.\n",
        frontmatter={"summary": "Use BEGIN IMMEDIATE for SQLite WAL writes."},
        status="current",
    )
    storage.upsert_page(
        proj.id,
        page_type="topic",
        title="Empty Topic",
        markdown="   \n",
        status="draft",
    )
    storage.upsert_page(
        proj.id,
        page_type="analysis",
        title="Old Analysis",
        markdown="Superseded analysis text.",
        status="superseded",
    )

    dry = bridge.sync_fragments(project="demo", direction="wiki-to-fragments", dry_run=True)
    assert dry == {
        **dry,
        "ok": True,
        "direction": "wiki-to-fragments",
        "dry_run": True,
        "created": 1,
        "updated": 0,
        "unchanged": 0,
    }
    assert frag_store.count() == 0

    first = bridge.sync_fragments(project="demo", direction="wiki-to-fragments")
    assert first["ok"] is True
    assert first["created"] == 1
    assert first["updated"] == 0
    assert first["unchanged"] == 0

    frags = frag_store.list_all(project="demo", scope="project", limit=50)
    assert len(frags) == 1
    synced_frag = frags[0]
    assert synced_frag.source_ref == f"wiki:{p1.id}"
    assert synced_frag.review_state == "approved"
    assert synced_frag.project == "demo"
    assert set(synced_frag.tags) >= {"demo", "wiki", "concept"}

    # Second run is idempotent
    second = bridge.sync_fragments(project="demo", direction="wiki-to-fragments")
    assert second["created"] == 0
    assert second["updated"] == 0
    assert second["unchanged"] == 1

    # Editing the page causes update on next sync
    tools.wiki_update_page(
        p1.id,
        markdown="# WAL Locking\n\nUse BEGIN IMMEDIATE and busy_timeout=5000.\n",
        project="demo",
    )
    third = bridge.sync_fragments(project="demo", direction="wiki-to-fragments")
    assert third["created"] == 0
    assert third["updated"] == 1
    assert third["unchanged"] == 0
    assert "busy_timeout=5000" in frag_store.get(synced_frag.id).content

    # Add a manual approved fragment and a candidate fragment (candidate must be excluded)
    manual_frag = frag_store.create(
        content="Run pytest from .venv/bin/python.",
        summary="Use project venv pytest",
        tags=["testing"],
        source_type="manual",
        project="demo",
    )
    cand_frag = frag_store.create(
        content="Unreviewed candidate note.",
        summary="Candidate note",
        source_type="auto-remembered",
        project="demo",
    )
    assert cand_frag.review_state == "candidate"

    f2w_dry = bridge.sync_fragments(project="demo", direction="fragments-to-wiki", dry_run=True)
    assert f2w_dry["created"] == 1
    assert storage.get_page_by_path(proj.id, "wiki/topics/Project-Fragments.md") is None

    f2w = bridge.sync_fragments(project="demo", direction="fragments-to-wiki")
    assert f2w["ok"] is True
    assert f2w["created"] == 1
    assert f2w["updated"] == 0
    topic = storage.get_page_by_path(proj.id, "wiki/topics/Project-Fragments.md")
    assert topic is not None
    assert manual_frag.id in topic.markdown
    assert "Use project venv pytest" in topic.markdown
    assert cand_frag.id not in topic.markdown

    # Idempotent fragments-to-wiki
    f2w_again = bridge.sync_fragments(project="demo", direction="fragments-to-wiki")
    assert f2w_again["unchanged"] == 1
    assert f2w_again["created"] == 0
    assert f2w_again["updated"] == 0

    # Round-trip wiki-to-fragments ignores auto-generated Project Fragments topic
    rt = bridge.sync_fragments(project="demo", direction="wiki-to-fragments")
    assert rt["created"] == 0
    assert rt["updated"] == 0
    assert rt["unchanged"] == 1


def test_wiki_cli_crud_and_sync_commands(hippo_env):
    from click.testing import CliRunner
    from hippocampus.cli.main import cli

    runner = CliRunner()
    runner.invoke(cli, ["wiki", "init", "--project", "demo", "--materialize"])
    runner.invoke(
        cli,
        ["wiki", "file-answer", "Cache Strategy", "--project", "demo", "-c", "Use LRU cache."],
    )

    get_res = runner.invoke(cli, ["wiki", "get", "cache strategy", "-p", "demo"])
    assert get_res.exit_code == 0, get_res.output
    get_out = _parse_json(get_res.output)
    assert get_out["ok"] is True
    assert get_out["page"]["title"] == "Cache Strategy"

    upd_res = runner.invoke(
        cli,
        [
            "wiki",
            "update",
            "cache strategy",
            "--stdin",
            "--title",
            "Cache Strategy V2",
            "--status",
            "current",
            "-p",
            "demo",
            "--materialize",
        ],
        input="Use bounded LRU cache.\n",
    )
    assert upd_res.exit_code == 0, upd_res.output
    upd_out = _parse_json(upd_res.output)
    assert upd_out["ok"] is True
    assert upd_out["page"]["title"] == "Cache Strategy V2"
    assert "bounded LRU" in upd_out["page"]["markdown"]

    sync_res = runner.invoke(
        cli,
        ["wiki", "sync-fragments", "-p", "demo", "--direction", "wiki-to-fragments"],
    )
    assert sync_res.exit_code == 0, sync_res.output
    sync_out = _parse_json(sync_res.output)
    assert sync_out["ok"] is True
    assert sync_out["created"] == 1

    f2w_res = runner.invoke(
        cli,
        ["wiki", "sync-fragments", "-p", "demo", "--direction", "fragments-to-wiki", "--dry-run"],
    )
    assert f2w_res.exit_code == 0, f2w_res.output
    f2w_out = _parse_json(f2w_res.output)
    assert f2w_out["ok"] is True
    assert f2w_out["dry_run"] is True
    assert f2w_out["created"] == 1

    del_res = runner.invoke(cli, ["wiki", "delete", "Cache Strategy V2", "-p", "demo"])
    assert del_res.exit_code == 0, del_res.output
    del_out = _parse_json(del_res.output)
    assert del_out["ok"] is True
    assert del_out["deleted"] is True
