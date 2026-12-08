"""Targeted Phase 2 tests for MCP tools, hooks, installer, and CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from click.testing import CliRunner


def test_end_progress_skips_wiki_init_when_disabled(hippo_env, tmp_path, monkeypatch):
    from hippocampus import config
    from hippocampus.mcp import tools
    from hippocampus.wiki import storage as wiki_storage

    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HIPPOCAMPUS_CLIENT", "codex")
    monkeypatch.setenv("HIPPOCAMPUS_CWD", str(workspace))
    assert bool(config.get_setting("wiki_enabled")) is False

    tools.log_progress(kind="ask", content="Test closeout without wiki init")
    out = tools.end_progress(summary="Done")
    assert out["rotated"] is True
    assert out["wiki_log"] is None
    assert wiki_storage.list_projects() == []


def test_end_progress_logs_to_existing_wiki_even_when_disabled(hippo_env, tmp_path, monkeypatch):
    from hippocampus import config
    from hippocampus.mcp import tools
    from hippocampus.wiki import workspace as wiki_workspace

    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HIPPOCAMPUS_CLIENT", "codex")
    monkeypatch.setenv("HIPPOCAMPUS_CWD", str(workspace))
    assert bool(config.get_setting("wiki_enabled")) is False

    wiki_workspace.init_project(workspace_path=str(workspace), materialize=False)
    tools.log_progress(kind="ask", content="Existing wiki closeout")
    out = tools.end_progress(summary="Logged to existing wiki")
    assert out["rotated"] is True
    assert out["wiki_log"] is not None
    assert out["wiki_log"]["ok"] is True
    assert out["wiki_log"]["initialized"] is False


def test_remember_similar_threshold_zero_is_preserved(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.embeddings import search as semantic_search
    from hippocampus.mcp import tools
    from hippocampus.storage import fragments as F

    config.set_setting("remember_similar_threshold", 0.0)
    first = F.create(content="alpha item", summary="alpha", tags=["t"], project="p")
    second = F.create(content="beta item", summary="beta", tags=["t"], project="p")

    monkeypatch.setattr("hippocampus.embeddings.load_provider", lambda: object())
    monkeypatch.setattr(semantic_search, "semantic_topk", lambda text, k, allowed_ids=None: [(first.id, 0.12)])

    hits = tools._similar_fragments(second)
    assert hits is not None
    assert len(hits) == 1 and hits[0]["id"] == first.id


def test_hooks_quote_paths_with_spaces(tmp_path):
    from hippocampus.clients import hooks

    spaced = tmp_path / "my dir" / "session-start.sh"
    submit = tmp_path / "my dir" / "submit.sh"
    post = tmp_path / "my dir" / "post.sh"
    guard = tmp_path / "my dir" / "a2a-guard.sh"
    pre = tmp_path / "my dir" / "pre-invocation.sh"

    claude = hooks._build_claude_format_entries("devin", spaced, submit, post_compaction_path=post)
    assert claude["SessionStart"][0]["hooks"][0]["command"] == f'bash "{spaced}" devin'
    assert claude["UserPromptSubmit"][0]["hooks"][0]["command"] == f'bash "{submit}" devin'
    assert claude["PostCompaction"][0]["hooks"][0]["command"] == f'bash "{post}" devin'

    cursor = hooks._build_cursor_entries("cursor", spaced, submit)
    assert cursor["sessionStart"][0]["command"] == f'bash "{spaced}" cursor'
    assert cursor["beforeSubmitPrompt"][0]["command"] == f'bash "{submit}" cursor'

    ag = hooks._build_antigravity_entry("antigravity", spaced, pre)
    assert ag["SessionStart"][0]["command"] == f'bash "{spaced}" antigravity'
    assert ag["PreInvocation"][0]["command"] == f'bash "{pre}" antigravity'

    guards = hooks._build_a2a_guard_entries("claude-code", guard)
    assert guards["PreToolUse"][0]["hooks"][0]["command"] == f'bash "{guard}" pretooluse claude-code'


def test_hook_templates_pass_double_dash_and_cli_accepts_dash_prompt(hippo_env, monkeypatch):
    import os
    from hippocampus.cli.main import cli
    from hippocampus.clients import hook_runner
    from hippocampus.storage import ledger as ledger_store, sessions

    monkeypatch.setenv("HIPPOCAMPUS_CLIENT", os.environ.get("HIPPOCAMPUS_CLIENT", "pytest"))

    repo_root = Path(__file__).resolve().parents[2]
    expected_hooks = {
        "session-start.sh.template": 'exec "$HIPPO_BIN" hook session-start --client "$CLIENT"',
        "user-prompt-submit.sh.template": 'exec "$HIPPO_BIN" hook user-prompt-submit --client "$CLIENT"',
        "post-compaction.sh.template": 'exec "$HIPPO_BIN" hook post-compaction --client "$CLIENT"',
        "cursor-session-start.sh.template": 'exec "$HIPPO_BIN" hook cursor-session-start --client "$CLIENT"',
        "cursor-before-submit.sh.template": 'exec "$HIPPO_BIN" hook cursor-before-submit --client "$CLIENT"',
        "antigravity-session-start.sh.template": 'exec "$HIPPO_BIN" hook session-start --client "$CLIENT"',
        "antigravity-pre-invocation.sh.template": 'exec "$HIPPO_BIN" hook pre-invocation --client "$CLIENT"',
    }
    for name, expected_exec in expected_hooks.items():
        text = (repo_root / "scripts" / "hooks" / name).read_text(encoding="utf-8")
        assert expected_exec in text
        assert "python3" not in text

    res = CliRunner().invoke(cli, ["progress", "log", "ask", "--client", "devin", "--", "-starts-with-dash"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["logged"] is True
    assert payload["entry"]["content"] == "-starts-with-dash"

    out = hook_runner.run(
        "user-prompt-submit",
        client="devin",
        stdin_text=json.dumps({"prompt": "-starts-with-dash-hook"}),
    )
    hook_payload = json.loads(out)
    assert hook_payload["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "-starts-with-dash-hook" in hook_payload["additionalContext"]
    sid = sessions.current_session_id("devin", open_if_missing=False)
    assert any(e.content == "-starts-with-dash-hook" for e in ledger_store.current_entries(sid))


def test_install_sh_syntax_and_safe_sync_instructions(tmp_path):
    import re
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    install_sh = repo_root / "scripts" / "install.sh"

    syntax = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    body = install_sh.read_text(encoding="utf-8")
    assert "_render_template()" in body
    assert not re.search(r"(?m)^\s*sed\b", body)
    assert "hippo config set sync_token $SYNC_TOKEN" not in body
    assert "HIPPO_SYNC_TOKEN" in body

    fn_match = re.search(r"_render_template\(\)\s*\{.*?\n\}", body, flags=re.DOTALL)
    assert fn_match is not None
    src = tmp_path / "tpl.txt"
    dst = tmp_path / "out.txt"
    src.write_text("bin=__HIPPO_BIN__ home=__HIPPO_HOME__", encoding="utf-8")
    cmd = (
        f"HIPPO_BIN={json.dumps(sys.executable)}\n"
        f"{fn_match.group(0)}\n"
        f'_render_template "{src}" "{dst}" "__HIPPO_BIN__=/a|b&c\\\\d" "__HIPPO_HOME__=/tmp/h"\n'
    )
    proc = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert dst.read_text(encoding="utf-8") == "bin=/a|b&c\\d home=/tmp/h"


def test_cli_sync_device_commands(hippo_env):
    from hippocampus.cli.main import cli

    runner = CliRunner()
    added = runner.invoke(cli, ["sync", "device", "add", "laptop"])
    assert added.exit_code == 0, added.output
    add_payload = json.loads(added.output)
    assert add_payload["device"] == "laptop"
    assert isinstance(add_payload["token"], str) and len(add_payload["token"]) >= 20

    listed = runner.invoke(cli, ["sync", "device", "list"])
    assert listed.exit_code == 0, listed.output
    list_payload = json.loads(listed.output)
    assert len(list_payload) == 1
    assert list_payload[0]["device"] == "laptop"
    assert list_payload[0]["active"] is True

    revoked = runner.invoke(cli, ["sync", "device", "revoke", "laptop"])
    assert revoked.exit_code == 0, revoked.output
    assert json.loads(revoked.output) == {"device": "laptop", "revoked": True}

    listed_after = runner.invoke(cli, ["sync", "device", "list"])
    assert listed_after.exit_code == 0, listed_after.output
    assert json.loads(listed_after.output)[0]["active"] is False
