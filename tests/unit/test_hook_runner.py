"""Unit tests for the single-process `hippocampus.clients.hook_runner` dispatcher."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path

import pytest


FALLBACKS = {
    "session-start": "{}",
    "user-prompt-submit": "{}",
    "pre-invocation": "{}",
    "post-compaction": "{}",
    "cursor-session-start": "{}",
    "cursor-before-submit": '{"continue": true}',
    "before-agent-start": "",
}


@pytest.fixture(autouse=True)
def _isolate_hook_env():
    """Prevent hook_runner env mutations from leaking across tests."""
    keys = (
        "HIPPOCAMPUS_CLIENT",
        "HIPPOCAMPUS_CWD",
        "WORKSPACE_FOLDER_PATHS",
        "HIPPOCAMPUS_SESSION_KEY",
        "HIPPOCAMPUS_CLAUDE_PID",
        "CLAUDE_CODE_SESSION_ID",
        "HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED",
    )
    saved = {key: os.environ.get(key) for key in keys}
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.mark.parametrize("var", ["HIPPOCAMPUS_DISABLE", "TE_SIDECALL"])
@pytest.mark.parametrize("event,expected", list(FALLBACKS.items()))
def test_kill_switch_skips_db_and_returns_safe_fallback(tmp_path, monkeypatch, var, event, expected):
    from hippocampus import config
    from hippocampus.clients import hook_runner

    home = tmp_path / ".hippocampus"
    monkeypatch.setenv("HIPPOCAMPUS_HOME", str(home))
    monkeypatch.setenv("HIPPOCAMPUS_VAULT", str(tmp_path / "vault"))
    monkeypatch.setenv(var, "1")
    importlib.reload(config)

    out = hook_runner.run(event, client="devin", stdin_text='{"prompt": "hi"}')
    assert out == expected
    assert not (home / "hippocampus.db").exists()


def test_session_start_devin_opens_session_and_includes_protocol_and_live(hippo_env):
    from hippocampus.clients import hook_runner
    from hippocampus.storage import sessions

    raw = hook_runner.run("session-start", client="devin", stdin_text="{}")
    payload = json.loads(raw)
    ctx = payload["hookSpecificOutput"]["additionalContext"]
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert payload["additionalContext"] == ctx
    assert "Hippocampus memory is ACTIVE" in ctx
    assert "Rules files may also carry a HIPPOCAMPUS block" in ctx
    assert "[Hippocampus]" in ctx
    assert sessions.current_session_id("devin", open_if_missing=False)


def test_session_start_antigravity_sets_cwd_and_inject_steps(hippo_env, tmp_path):
    from hippocampus.clients import hook_runner

    ws = tmp_path / "ag-ws"
    ws.mkdir()
    raw = hook_runner.run(
        "session-start",
        client="antigravity",
        stdin_text=json.dumps({"conversationId": "c1", "workspacePaths": [str(ws)]}),
    )
    payload = json.loads(raw)
    msg = payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Hippocampus memory is ACTIVE" in msg
    assert "SessionStart and PreInvocation hooks" in msg
    assert "~/.gemini/config/rules/hippocampus.md" in msg
    assert "[Hippocampus]" in msg
    assert os.environ["HIPPOCAMPUS_CWD"] == str(ws)


def test_cursor_session_start_sets_workspace_and_additional_context(hippo_env, tmp_path):
    from hippocampus.clients import hook_runner

    ws = tmp_path / "cursor-ws"
    ws.mkdir()
    raw = hook_runner.run(
        "cursor-session-start",
        client="cursor",
        stdin_text=json.dumps({"workspace_roots": [str(ws)]}),
    )
    payload = json.loads(raw)
    ctx = payload["additional_context"]
    assert "Hippocampus memory is ACTIVE" in ctx
    assert "~/.cursor/rules/hippocampus.mdc" in ctx
    assert "[Hippocampus]" in ctx
    assert os.environ["WORKSPACE_FOLDER_PATHS"] == str(ws)


def test_user_prompt_submit_logs_transcript_ask_autoremember_and_dash_prompt(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.clients import hook_runner
    from hippocampus.storage import ledger as ledger_store, sessions, transcript as transcript_store

    config.set_setting("transcript_capture_enabled", True)
    config.set_setting("autoremember_enabled", True)

    prompt = "-starts-with-dash please always remember to verify SQLite WAL backups before rotating."
    raw = hook_runner.run(
        "user-prompt-submit",
        client="devin",
        stdin_text=json.dumps({"prompt": prompt}),
    )
    payload = json.loads(raw)
    assert payload["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "-starts-with-dash" in payload["additionalContext"]
    assert "HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED" not in os.environ

    sid = sessions.current_session_id("devin", open_if_missing=False)
    asks = [e for e in ledger_store.current_entries(sid) if e.kind == "ask"]
    assert any(e.content == prompt[:500] for e in asks)

    # Full prompt logged once in transcript (not duplicated by log_progress).
    t_rows = transcript_store.current_entries(sid)
    user_rows = [r for r in t_rows if r.role == "user"]
    assert len(user_rows) == 1
    assert user_rows[0].content == prompt

    # Autoremember persisted a rule fragment from the trigger phrase.
    from hippocampus.storage import fragments as frag_store

    assert any("auto-remembered" in f.tags for f in frag_store.list_all())

    # Envelope prompts must not be logged as asks.
    hook_runner.run(
        "user-prompt-submit",
        client="devin",
        stdin_text=json.dumps({"prompt": "<task-notification>done</task-notification>"}),
    )
    asks_after = [e for e in ledger_store.current_entries(sid) if e.kind == "ask"]
    assert len(asks_after) == len(asks)


def test_pre_invocation_antigravity_dedup_and_tmpdir(hippo_env, tmp_path, monkeypatch):
    from hippocampus.clients import hook_runner
    from hippocampus.storage import ledger as ledger_store, sessions

    custom_tmp = tmp_path / "custom-tmp"
    custom_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    ws = tmp_path / "ag-proj"
    ws.mkdir()

    # Empty input -> {}
    assert hook_runner.run("pre-invocation", client="antigravity", stdin_text="") == "{}"

    conv_id = "conv-dedup-1"
    # Turn 1, invocation 0 -> runs
    out1 = hook_runner.run(
        "pre-invocation",
        client="antigravity",
        stdin_text=json.dumps({
            "conversationId": conv_id,
            "invocationNum": 0,
            "initialNumSteps": 2,
            "cwd": str(ws),
            "lastUserInput": "line one\nline two",
        }),
    )
    p1 = json.loads(out1)
    assert "[Hippocampus]" in p1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert os.environ["HIPPOCAMPUS_CWD"] == str(ws)

    uid = os.getuid() if hasattr(os, "getuid") else 0
    state_file = custom_tmp / f"hippo-ag-turns-{uid}" / f"{conv_id}.json"
    assert state_file.exists()

    sid = sessions.current_session_id("antigravity", open_if_missing=False)
    asks = [e for e in ledger_store.current_entries(sid) if e.kind == "ask"]
    assert asks[-1].content == "line one line two"

    # Turn 1, invocation 1 (same prompt) -> deduplicated to {}
    out2 = hook_runner.run(
        "pre-invocation",
        client="antigravity",
        stdin_text=json.dumps({
            "conversationId": conv_id,
            "invocationNum": 1,
            "initialNumSteps": 2,
            "cwd": str(ws),
            "lastUserInput": "line one\nline two",
        }),
    )
    assert out2 == "{}"

    # Turn 2 (new initialNumSteps, invocationNum=0) -> runs again
    out3 = hook_runner.run(
        "pre-invocation",
        client="antigravity",
        stdin_text=json.dumps({
            "conversationId": conv_id,
            "invocationNum": 0,
            "initialNumSteps": 6,
            "cwd": str(ws),
            "lastUserInput": "line one\nline two",
        }),
    )
    p3 = json.loads(out3)
    assert "injectSteps" in p3


def test_post_compaction_refreshes_rules_and_returns_context(hippo_env, monkeypatch):
    from hippocampus import config
    from hippocampus.clients import hook_runner, injector, registry

    # Verify real injector.inject_all runs and writes devin's rules file.
    out = hook_runner.run(
        "post-compaction",
        client="devin",
        stdin_text=json.dumps({"summary": "compacted kafka discussion"}),
    )
    payload = json.loads(out)
    assert payload["hookSpecificOutput"]["hookEventName"] == "PostCompaction"
    assert "[Hippocampus]" in payload["additionalContext"]
    devin_spec = registry.by_name("devin")
    assert devin_spec is not None and devin_spec.rules_path.exists()
    assert config.INJECTION_MARKER_START in devin_spec.rules_path.read_text(encoding="utf-8")

    # Verify injector.inject_all is called with commit=True, only=[client].
    calls: list[tuple[bool, list[str]]] = []
    monkeypatch.setattr(
        injector,
        "inject_all",
        lambda *, limit=None, only=None, commit=True: calls.append((commit, list(only or []))) or {},
    )
    out2 = hook_runner.run(
        "post-compaction",
        client="devin",
        stdin_text=json.dumps({"summary": "post-compact mock"}),
    )
    assert json.loads(out2)["hookSpecificOutput"]["hookEventName"] == "PostCompaction"
    assert calls == [(True, ["devin"])]


def test_cursor_before_submit_logs_ask_and_returns_continue(hippo_env, tmp_path):
    from hippocampus.clients import hook_runner
    from hippocampus.storage import ledger as ledger_store, sessions

    ws = tmp_path / "cur-proj"
    ws.mkdir()
    out = hook_runner.run(
        "cursor-before-submit",
        client="cursor",
        stdin_text=json.dumps({"prompt": "explain cursor hook", "workspace_roots": [str(ws)]}),
    )
    assert out == '{"continue": true}'
    assert os.environ["WORKSPACE_FOLDER_PATHS"] == str(ws)
    sid = sessions.current_session_id("cursor", open_if_missing=False)
    assert any(e.kind == "ask" and e.content == "explain cursor hook" for e in ledger_store.current_entries(sid))


def test_before_agent_start_pi_handles_plain_text_and_empty_stdin(hippo_env):
    from hippocampus.clients import hook_runner
    from hippocampus.storage import ledger as ledger_store, sessions

    out = hook_runner.run("before-agent-start", client="pi", stdin_text="check pi plain stdin")
    assert "[Hippocampus]" in out
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)

    sid = sessions.current_session_id("pi", open_if_missing=False)
    assert any(e.kind == "ask" and e.content == "check pi plain stdin" for e in ledger_store.current_entries(sid))

    # Empty stdin (e.g. peer prompt masked by extension) logs nothing new but returns context.
    before_count = len(ledger_store.current_entries(sid))
    out_empty = hook_runner.run("before-agent-start", client="pi", stdin_text="")
    assert "[Hippocampus]" in out_empty
    assert len(ledger_store.current_entries(sid)) == before_count


def test_claude_code_session_binding_via_json_and_env_fallback(hippo_env, monkeypatch):
    from hippocampus.clients import hook_runner
    from hippocampus.storage import sessions

    monkeypatch.setenv("HIPPOCAMPUS_CLAUDE_PID", "54321")
    out1 = hook_runner.run(
        "session-start",
        client="claude-code",
        stdin_text=json.dumps({"session_id": "sid-from-json"}),
    )
    assert json.loads(out1)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert os.environ["HIPPOCAMPUS_SESSION_KEY"] == "cc-sid-from-json"
    ptr = sessions._pid_pointer_path("54321")
    assert ptr.exists() and ptr.read_text(encoding="utf-8").strip() == "cc-sid-from-json"

    # Fallback to CLAUDE_CODE_SESSION_ID when JSON omits session_id.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-from-env")
    hook_runner.run(
        "user-prompt-submit",
        client="claude-code",
        stdin_text=json.dumps({"prompt": "follow up prompt"}),
    )
    assert os.environ["HIPPOCAMPUS_SESSION_KEY"] == "cc-sid-from-env"
    assert ptr.read_text(encoding="utf-8").strip() == "cc-sid-from-env"


def test_hook_runner_degrades_to_safe_fallback_on_error(hippo_env, monkeypatch):
    from hippocampus.clients import hook_runner

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(hook_runner, "_dispatch", _boom)
    for event, expected in FALLBACKS.items():
        assert hook_runner.run(event, client="devin", stdin_text="{}") == expected
