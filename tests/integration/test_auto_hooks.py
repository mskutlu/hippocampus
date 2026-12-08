"""Tests for V1.4 auto-trigger hooks installer."""

from __future__ import annotations

import json
import os
from pathlib import Path


def test_install_creates_scripts_and_registers_hooks(tmp_path, monkeypatch):
    """`install_all` must drop executable scripts and add entries to all configs."""
    from hippocampus.clients import hooks

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    # Pretend to find a hippo binary on PATH.
    monkeypatch.setenv("HIPPOCAMPUS_HIPPO_BIN", "/opt/fake/bin/hippo")
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    results = hooks.install_all()
    assert len(results) == 4

    # Devin gets 3 scripts (start, submit, post-compaction); Claude Code gets 3 (+ a2a guard);
    # Antigravity gets 2; Cursor gets 2.
    devin_result = next(r for r in results if r["client"] == "devin")
    claude_result = next(r for r in results if r["client"] == "claude-code")
    antigravity_result = next(r for r in results if r["client"] == "antigravity")
    cursor_result = next(r for r in results if r["client"] == "cursor")
    assert len(devin_result["scripts"]) == 3
    assert any("post-compaction" in s for s in devin_result["scripts"])
    assert len(claude_result["scripts"]) == 3
    assert len(antigravity_result["scripts"]) == 2
    assert len(cursor_result["scripts"]) == 2

    for r in results:
        for script in r["scripts"]:
            p = Path(script)
            assert p.exists()
            if os.name != "nt":
                assert p.stat().st_mode & 0o111  # executable
            body = p.read_text()
            assert "/opt/fake/bin/hippo" in body

    # Devin config check
    devin_cfg = json.loads((fake_home / ".config" / "devin" / "config.json").read_text())
    hooks_obj = devin_cfg.get("hooks", {})
    assert "SessionStart" in hooks_obj
    assert "UserPromptSubmit" in hooks_obj
    assert "PostCompaction" in hooks_obj  # NEW in V1.5
    for evt in ("SessionStart", "UserPromptSubmit", "PostCompaction"):
        for entry in hooks_obj[evt]:
            for h in entry["hooks"]:
                assert h["tag"] == "hippocampus-v1"

    # Claude Code check — no PostCompaction (not supported yet).
    claude_cfg = json.loads((fake_home / ".claude" / "settings.json").read_text())
    claude_hooks = claude_cfg.get("hooks", {})
    assert "SessionStart" in claude_hooks
    assert "UserPromptSubmit" in claude_hooks
    assert "PostCompaction" not in claude_hooks
    assert "PreToolUse" in claude_hooks and "Stop" in claude_hooks  # a2a guard
    submit_cmds = [h["command"] for e in claude_hooks["UserPromptSubmit"] for h in e["hooks"]]
    assert len(submit_cmds) == 2 and any("a2a-guard.sh" in c and " prompt " in c for c in submit_cmds)  # busy marker beside the context hook
    assert "PreToolUse" not in hooks_obj

    # Antigravity check — ~/.gemini/config/hooks.json named hook with flat
    # SessionStart + PreInvocation handler arrays (no matcher/nested hooks).
    antigravity_cfg = json.loads((fake_home / ".gemini" / "config" / "hooks.json").read_text())
    antigravity_hooks = antigravity_cfg["hippocampus"]
    assert "SessionStart" in antigravity_hooks
    assert "PreInvocation" in antigravity_hooks
    assert "UserPromptSubmit" not in antigravity_hooks
    assert "PostCompaction" not in antigravity_hooks
    assert "PreToolUse" not in antigravity_hooks
    for evt in ("SessionStart", "PreInvocation"):
        entries = antigravity_hooks[evt]
        assert len(entries) == 1
        assert entries[0]["type"] == "command"
        assert "matcher" not in entries[0]
        assert "hooks" not in entries[0]
        assert "tag" not in entries[0]
        assert "session-start.sh" in entries[0]["command"] or "pre-invocation.sh" in entries[0]["command"]

    # Cursor check — flat command-dict schema, camelCase events, version field.
    cursor_cfg = json.loads((fake_home / ".cursor" / "hooks.json").read_text())
    assert cursor_cfg.get("version") == 1
    cursor_hooks = cursor_cfg.get("hooks", {})
    assert "sessionStart" in cursor_hooks
    assert "beforeSubmitPrompt" in cursor_hooks
    # Cursor has no PostCompaction-style injection event we use.
    for evt in ("sessionStart", "beforeSubmitPrompt"):
        entries = cursor_hooks[evt]
        assert len(entries) == 1
        # Flat shape: command lives directly on the entry, not in a nested list.
        assert "/opt/fake/bin/hippo" not in entries[0]["command"]  # baked into script, not config
        assert entries[0]["tag"] == "hippocampus-v1"
        assert "session-start.sh" in entries[0]["command"] or "before-submit.sh" in entries[0]["command"]


def test_install_is_idempotent(tmp_path, monkeypatch):
    from hippocampus.clients import hooks

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    hooks.install_all()
    hooks.install_all()  # second run should NOT double-register

    devin_cfg = json.loads((fake_home / ".config" / "devin" / "config.json").read_text())
    for evt in ("SessionStart", "UserPromptSubmit", "PostCompaction"):
        assert len(devin_cfg["hooks"][evt]) == 1
        assert len(devin_cfg["hooks"][evt][0]["hooks"]) == 1

    # Cursor must also be idempotent (flat schema).
    cursor_cfg = json.loads((fake_home / ".cursor" / "hooks.json").read_text())
    for evt in ("sessionStart", "beforeSubmitPrompt"):
        assert len(cursor_cfg["hooks"][evt]) == 1

    # Antigravity must also be idempotent (~/.gemini/config/hooks.json).
    ag_cfg = json.loads((fake_home / ".gemini" / "config" / "hooks.json").read_text())
    assert list(ag_cfg.keys()) == ["hippocampus"]
    for evt in ("SessionStart", "PreInvocation"):
        assert len(ag_cfg["hippocampus"][evt]) == 1


def test_uninstall_removes_only_hippocampus(tmp_path, monkeypatch):
    from hippocampus.clients import hooks

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    # Seed the Devin config with an unrelated hook that should survive.
    other_hook = {
        "SessionStart": [
            {"matcher": "", "hooks": [{"type": "command", "command": "echo hi", "tag": "not-us"}]}
        ]
    }
    cfg_path = fake_home / ".config" / "devin" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"hooks": other_hook}))

    # Seed Antigravity hooks.json with an unrelated named hook + legacy settings.json.
    ag_cfg_path = fake_home / ".gemini" / "config" / "hooks.json"
    ag_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    ag_cfg_path.write_text(json.dumps({"other-hook": {"SessionStart": [{"type": "command", "command": "echo ok"}]}}))
    legacy_ag = fake_home / ".gemini" / "antigravity" / "settings.json"
    legacy_ag.parent.mkdir(parents=True, exist_ok=True)
    legacy_ag.write_text(json.dumps({"hooks": {
        "SessionStart": [
            {"matcher": "", "hooks": [{"type": "command", "command": "bash /old/hippocampus-hooks/session-start.sh antigravity", "tag": "hippocampus-v1"}]},
            {"matcher": "", "hooks": [{"type": "command", "command": "echo keep", "tag": "not-us"}]},
        ]
    }}))

    hooks.install_all()
    # Install strips legacy hippocampus hooks from ~/.gemini/antigravity/settings.json
    # while keeping unrelated entries intact.
    legacy_after_install = json.loads(legacy_ag.read_text())
    legacy_cmds = [h["command"] for e in legacy_after_install["hooks"]["SessionStart"] for h in e["hooks"]]
    assert legacy_cmds == ["echo keep"]

    hooks.uninstall_all()

    remaining = json.loads(cfg_path.read_text()).get("hooks", {})
    # Unrelated hook is preserved
    assert remaining["SessionStart"][0]["hooks"][0]["command"] == "echo hi"
    # Hippocampus hook is gone
    all_cmds = [h["command"] for e in remaining.get("SessionStart", []) for h in e["hooks"]]
    assert not any("hippocampus" in c for c in all_cmds)

    # Antigravity unrelated hook is preserved and hippocampus is removed.
    ag_remaining = json.loads(ag_cfg_path.read_text())
    assert "other-hook" in ag_remaining
    assert "hippocampus" not in ag_remaining


def test_status_reports_per_client(tmp_path, monkeypatch):
    from hippocampus.clients import hooks

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    report = hooks.status()
    # devin + claude-code + antigravity + cursor (shell hooks) + pi (TS extension)
    assert len(report) == 5
    for r in report:
        for ev, installed in r["installed"].items():
            assert installed is False, f"unexpected initial install: {r['client']}/{ev}"

    hooks.install_all()
    report_after = hooks.status()
    devin = next(r for r in report_after if r["client"] == "devin")
    claude = next(r for r in report_after if r["client"] == "claude-code")
    antigravity = next(r for r in report_after if r["client"] == "antigravity")
    cursor = next(r for r in report_after if r["client"] == "cursor")
    pi = next(r for r in report_after if r["client"] == "pi")

    assert devin["installed"]["SessionStart"] is True
    assert devin["installed"]["UserPromptSubmit"] is True
    assert devin["installed"]["PostCompaction"] is True  # NEW in V1.5

    assert claude["installed"]["SessionStart"] is True
    assert claude["installed"]["UserPromptSubmit"] is True
    assert claude["installed"]["PreToolUse"] is True and claude["installed"]["Stop"] is True
    # Claude Code doesn't get PostCompaction at all — report should not pretend it's expected.
    assert "PostCompaction" not in claude["installed"]

    assert antigravity["installed"]["SessionStart"] is True
    assert antigravity["installed"]["PreInvocation"] is True
    assert "UserPromptSubmit" not in antigravity["installed"]
    assert "PostCompaction" not in antigravity["installed"]

    assert cursor["installed"]["sessionStart"] is True
    assert cursor["installed"]["beforeSubmitPrompt"] is True
    # Cursor has no PostCompaction / UserPromptSubmit context-injection event.
    assert "PostCompaction" not in cursor["installed"]

    # Pi hooks live inside the TypeScript extension — install_all only handles
    # Devin + Claude Code + Antigravity shell hooks, so Pi stays False until `hippo register`.
    assert pi["installed"]["session_start"] is False
    assert pi["installed"]["before_agent_start"] is False
    assert pi["installed"]["session_shutdown"] is False

    # Drop a fake index.ts to simulate `hippo register` and confirm status flips.
    pi_index = fake_home / ".pi" / "agent" / "extensions" / "hippocampus" / "index.ts"
    pi_index.parent.mkdir(parents=True, exist_ok=True)
    pi_index.write_text("// fake", encoding="utf-8")

    report_pi = next(r for r in hooks.status() if r["client"] == "pi")
    assert report_pi["installed"]["session_start"] is True
    assert report_pi["installed"]["before_agent_start"] is True
    assert report_pi["installed"]["session_shutdown"] is True


def test_post_compaction_script_emits_additional_context(tmp_path, monkeypatch):
    """The rendered post-compaction script must produce a JSON envelope
    with hookEventName=PostCompaction and a non-empty additionalContext
    when given a realistic stdin payload."""
    import os
    import subprocess

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    # Point the rendered script at the test interpreter's hippo entry point.
    repo_root = Path(__file__).resolve().parents[2]
    hippo_bin = repo_root / ".venv" / "bin" / "hippo"
    if not hippo_bin.exists():
        # Fallback: skip if there's no installed hippo binary (CI uses uv sync).
        import pytest

        pytest.skip("hippo binary not available in repo .venv")
    monkeypatch.setenv("HIPPOCAMPUS_HIPPO_BIN", str(hippo_bin))

    from hippocampus.clients import hooks

    hooks.install_all()
    script = fake_home / ".config" / "devin" / "hippocampus-hooks" / "devin" / "post-compaction.sh"
    assert script.exists()

    env = dict(os.environ)
    env.setdefault("HIPPOCAMPUS_HOME", str(tmp_path / ".hippocampus"))
    env.setdefault("HIPPOCAMPUS_VAULT", str(tmp_path / "vault"))

    proc = subprocess.run(
        ["bash", str(script), "devin"],
        input=json.dumps({"summary": "compacted; was talking about kafka idempotency."}),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    # Either we have hookSpecificOutput with PostCompaction, or {} when hippo
    # isn't installed cleanly — in this test fixture it's installed.
    assert payload, "post-compaction script returned empty payload"
    if "hookSpecificOutput" in payload:
        assert payload["hookSpecificOutput"]["hookEventName"] == "PostCompaction"
        assert payload["hookSpecificOutput"]["additionalContext"]


def test_antigravity_hooks_emit_inject_steps_and_dedupe_turns(tmp_path, monkeypatch):
    """Antigravity SessionStart and PreInvocation scripts must emit the native
    `injectSteps` schema and PreInvocation must skip repeated model invocations
    within the same user turn."""
    import subprocess

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    repo_root = Path(__file__).resolve().parents[2]
    hippo_bin = repo_root / ".venv" / "bin" / "hippo"
    if not hippo_bin.exists():
        import pytest

        pytest.skip("hippo binary not available in repo .venv")
    monkeypatch.setenv("HIPPOCAMPUS_HIPPO_BIN", str(hippo_bin))

    from hippocampus.clients import hooks

    hooks.install_all()
    start_script = fake_home / ".gemini" / "config" / "hooks" / "hippocampus-hooks" / "session-start.sh"
    pre_script = fake_home / ".gemini" / "config" / "hooks" / "hippocampus-hooks" / "pre-invocation.sh"
    assert start_script.exists()
    assert pre_script.exists()

    env = dict(os.environ)
    env["HIPPOCAMPUS_HOME"] = str(tmp_path / ".hippocampus")
    env["HIPPOCAMPUS_VAULT"] = str(tmp_path / "vault")
    env["TMPDIR"] = str(tmp_path / "tmp")
    (tmp_path / "tmp").mkdir()

    # SessionStart emits injectSteps with nested systemMessage.systemMessage
    conv_id = "conv-test-antigravity-1"
    start_proc = subprocess.run(
        ["bash", str(start_script), "antigravity"],
        input=json.dumps({"hookEventName": "SessionStart", "conversationId": conv_id, "cwd": str(tmp_path)}),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert start_proc.returncode == 0, start_proc.stderr
    start_payload = json.loads(start_proc.stdout)
    assert "injectSteps" in start_payload
    assert len(start_payload["injectSteps"]) == 1
    msg = start_payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Hippocampus memory is ACTIVE" in msg

    # PreInvocation turn 1, invocation 0 -> runs and injects
    pre_turn1_inv0 = subprocess.run(
        ["bash", str(pre_script), "antigravity"],
        input=json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "initialNumSteps": 2,
            "cwd": str(tmp_path),
            "lastUserInput": "check kafka idempotency",
        }),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert pre_turn1_inv0.returncode == 0, pre_turn1_inv0.stderr
    p1 = json.loads(pre_turn1_inv0.stdout)
    assert "injectSteps" in p1
    assert "[Hippocampus]" in p1["injectSteps"][0]["systemMessage"]["systemMessage"]

    # PreInvocation turn 1, invocation 1 (tool loop, same prompt) -> skipped ({})
    pre_turn1_inv1 = subprocess.run(
        ["bash", str(pre_script), "antigravity"],
        input=json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 1,
            "initialNumSteps": 2,
            "cwd": str(tmp_path),
            "lastUserInput": "check kafka idempotency",
        }),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert pre_turn1_inv1.returncode == 0, pre_turn1_inv1.stderr
    assert json.loads(pre_turn1_inv1.stdout) == {}

    # PreInvocation turn 2 (same prompt text, new turn: invocationNum=0, higher initialNumSteps) -> runs again
    pre_turn2_inv0 = subprocess.run(
        ["bash", str(pre_script), "antigravity"],
        input=json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "initialNumSteps": 6,
            "cwd": str(tmp_path),
            "lastUserInput": "check kafka idempotency",
        }),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert pre_turn2_inv0.returncode == 0, pre_turn2_inv0.stderr
    p2 = json.loads(pre_turn2_inv0.stdout)
    assert "injectSteps" in p2
