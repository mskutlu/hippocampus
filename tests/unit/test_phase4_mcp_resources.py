"""Unit tests for Phase 4 Workstream 4B: Native MCP Resources, Prompts & Wiki CRUD Tools."""

from __future__ import annotations

import asyncio
import json
import warnings

import pytest


def test_list_resources_and_templates(hippo_env):
    from hippocampus.mcp import server

    resources = asyncio.run(server.handle_list_resources())
    by_uri = {str(r.uri): r for r in resources}
    assert set(by_uri) == {
        "hippocampus://handoff/current",
        "hippocampus://top-fragments",
        "hippocampus://stats",
    }
    assert by_uri["hippocampus://handoff/current"].mimeType == "text/markdown"
    assert by_uri["hippocampus://top-fragments"].mimeType == "text/markdown"
    assert by_uri["hippocampus://stats"].mimeType == "application/json"

    templates = asyncio.run(server.handle_list_resource_templates())
    assert len(templates) == 1
    assert templates[0].uriTemplate == "hippocampus://wiki/{project}/index"
    assert templates[0].mimeType == "text/markdown"


def test_read_resource_all_four_uris_and_unknown(hippo_env):
    from mcp import types

    from hippocampus.mcp import server, tools

    # Capabilities advertise resources & prompts
    caps = server.server.create_initialization_options().capabilities
    assert caps.resources is not None
    assert caps.prompts is not None

    # 1. handoff/current fallback before any session, then after log_progress
    empty_handoff = asyncio.run(server.handle_read_resource("hippocampus://handoff/current"))
    assert len(empty_handoff) == 1
    assert empty_handoff[0].mime_type == "text/markdown"
    assert "no active session handoff" in empty_handoff[0].content

    tools.log_progress(kind="goal", content="Implement native MCP resources")
    live_handoff = asyncio.run(server.handle_read_resource("hippocampus://handoff/current"))
    assert "Implement native MCP resources" in live_handoff[0].content

    # 2. top-fragments
    tools.remember(
        content="Always use .venv/bin/python -m pytest for tests.",
        summary="Use venv pytest",
        tags=["testing"],
        pinned=True,
    )
    top_res = asyncio.run(server.handle_read_resource("hippocampus://top-fragments"))
    assert top_res[0].mime_type == "text/markdown"
    assert "Use venv pytest" in top_res[0].content

    # 3. stats
    stats_res = asyncio.run(server.handle_read_resource("hippocampus://stats"))
    assert stats_res[0].mime_type == "application/json"
    parsed = json.loads(stats_res[0].content)
    assert parsed["total_fragments"] >= 1
    assert "pinned_fragments" in parsed

    # 4. wiki/{project}/index
    with pytest.raises(ValueError, match="wiki not initialized"):
        asyncio.run(server.handle_read_resource("hippocampus://wiki/demo/index"))

    tools.wiki_init(project="demo")
    tools.wiki_file_answer("Notes", "Wiki note body.", project="demo")
    wiki_res = asyncio.run(server.handle_read_resource("hippocampus://wiki/demo/index"))
    assert wiki_res[0].mime_type == "text/markdown"
    assert "Demo Wiki Index" in wiki_res[0].content
    assert "Notes" in wiki_res[0].content

    # Request dispatcher round-trip emits no deprecation warnings
    req = types.ReadResourceRequest(
        method="resources/read",
        params=types.ReadResourceRequestParams(uri="hippocampus://stats"),
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sdk_result = asyncio.run(server.server.request_handlers[types.ReadResourceRequest](req))
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert sdk_result.root.contents[0].mimeType == "application/json"

    with pytest.raises(ValueError, match="unknown resource URI"):
        asyncio.run(server.handle_read_resource("hippocampus://unknown/thing"))


def test_list_and_get_prompts(hippo_env):
    from hippocampus import dream
    from hippocampus.mcp import server
    from hippocampus.storage import fragments as frag_store

    prompts = asyncio.run(server.handle_list_prompts())
    by_name = {p.name: p for p in prompts}
    assert set(by_name) == {"dream", "review-triage"}
    assert by_name["dream"].arguments[0].name == "limit"
    assert by_name["review-triage"].arguments[0].name == "limit"

    dream_res = asyncio.run(server.handle_get_prompt("dream", {"limit": "7"}))
    assert len(dream_res.messages) == 1
    assert dream_res.messages[0].role == "user"
    assert dream_res.messages[0].content.text == dream.render(7)

    # Create one approved fragment and two candidate fragments
    frag_store.create(content="Approved fact.", summary="Approved", source_type="manual", project="demo")
    cand1 = frag_store.create(
        content="Candidate one summary content.",
        summary="Candidate 1",
        source_type="auto-remembered",
        project="demo",
    )
    cand2 = frag_store.create(
        content="Candidate two summary content.",
        summary="Candidate 2",
        source_type="session-summary",
        project="demo",
    )

    triage_res = asyncio.run(server.handle_get_prompt("review-triage", {"limit": "1"}))
    assert len(triage_res.messages) == 1
    triage_text = triage_res.messages[0].content.text
    assert "Candidates (1):" in triage_text
    assert cand2.id in triage_text or cand1.id in triage_text
    assert "neighbors" in triage_text
    assert "Approved fact." not in triage_text

    with pytest.raises(ValueError, match="unknown prompt"):
        asyncio.run(server.handle_get_prompt("nonexistent", None))

    with pytest.raises(ValueError, match="invalid limit"):
        asyncio.run(server.handle_get_prompt("dream", {"limit": "abc"}))


def test_wiki_crud_tools_dispatch_via_mcp_server(hippo_env):
    from hippocampus.mcp import server

    asyncio.run(server.handle_call_tool("wiki_init", {"project": "demo"}))
    asyncio.run(
        server.handle_call_tool(
            "wiki_file_answer",
            {"title": "MCP Spec", "markdown": "Initial text", "project": "demo"},
        )
    )
    got = asyncio.run(server.handle_call_tool("wiki_get_page", {"page": "mcp spec", "project": "demo"}))
    assert got["ok"] is True
    assert got["page"]["title"] == "MCP Spec"

    upd = asyncio.run(
        server.handle_call_tool(
            "wiki_update_page",
            {"page": "mcp spec", "markdown": "Updated text", "status": "current", "project": "demo"},
        )
    )
    assert upd["ok"] is True
    assert upd["page"]["status"] == "current"

    dlt = asyncio.run(server.handle_call_tool("wiki_delete_page", {"page": "mcp spec", "project": "demo"}))
    assert dlt["ok"] is True
    assert dlt["deleted"] is True
