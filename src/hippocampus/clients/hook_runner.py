"""Single-process hook dispatcher for Hippocampus lifecycle hooks.

All shell hook wrappers and the Pi extension delegate here via
`hippo hook <event> --client <client>` so hook execution avoids spawning
multiple Python subprocesses per turn.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger("hippocampus.hook_runner")

_EVENT_ALIASES = {
    "session-start": "session-start",
    "sessionstart": "session-start",
    "antigravity-session-start": "session-start",
    "user-prompt-submit": "user-prompt-submit",
    "userpromptsubmit": "user-prompt-submit",
    "pre-invocation": "pre-invocation",
    "preinvocation": "pre-invocation",
    "antigravity-pre-invocation": "pre-invocation",
    "post-compaction": "post-compaction",
    "postcompaction": "post-compaction",
    "cursor-session-start": "cursor-session-start",
    "cursor-before-submit": "cursor-before-submit",
    "beforesubmitprompt": "cursor-before-submit",
    "before-submit-prompt": "cursor-before-submit",
    "before-agent-start": "before-agent-start",
    "beforeagentstart": "before-agent-start",
}

_PROTOCOL_BODY = """## Hippocampus memory is ACTIVE for this session.

You have access to MCP tools for both long-term and working memory. Follow
this protocol reflexively — the user should never have to ask you to use it:

Working memory (short-term, per session):
- After **every** user message, call log_progress(kind="ask", content="<one-line paraphrase>") if it has not been auto-logged.
- After **every** completed action, call log_progress(kind="done", content="<what you did>").
- On decisions: log_progress(kind="decision", content="<decision>").
- On blockers: log_progress(kind="blocker", content="<blocker>").
- On planned next steps: log_progress(kind="next", content="<next>").
- Call get_progress() if you need more detail than the WORKING block shows.

Long-term memory (cross-session, cross-client):
- Before answering anything domain-specific, call recall(query="...") to pull relevant fragments. Each recall boosts confidence on the hits.
- When you learn something durable, call remember(content=..., summary=..., tags=[...], pinned=<bool>).
- When a recalled fragment is wrong, call forget(fragment_id=..., reason=...).
- If you know the correct fact, call remember(..., supersedes="<old id>") instead of only forget.
- What to remember: durable facts (decisions + rationale, owners, constraints, gotchas); dates as YYYY-MM-DD.
- Never remember live state a tool owns (MR/PR/ticket status, pod/deploy state, counts); fetch it live.
- If remember returns similar fragments, prefer supersedes="<id>" over a parallel fragment.
- At task completion, call end_progress(distill_to_fragment=true, summary="...") to rotate the session and condense the ledger into a long-term fragment."""

_PROTOCOL_CURSOR_BODY = _PROTOCOL_BODY.replace(
    'call log_progress(kind="ask", content="<one-line paraphrase>") if it has not been auto-logged.',
    'call log_progress(kind="ask", content="<one-line paraphrase>").',
)

_PROTOCOL_FOOTER_DEFAULT = """The live working ledger and the top long-term fragments are injected on
every turn as additionalContext from this hook; that payload is the source
of truth. Rules files may also carry a HIPPOCAMPUS block (global fragments,
and for some clients a WORKING snapshot) that is loaded once and may be stale."""

_PROTOCOL_FOOTER_ANTIGRAVITY = """The live working ledger and top long-term fragments are injected via
SessionStart and PreInvocation hooks; that payload is the source of truth.
Your always-on global rule (~/.gemini/config/rules/hippocampus.md) also
carries the HIPPOCAMPUS marker blocks."""

_PROTOCOL_FOOTER_CURSOR = """The top-N long-term fragments and the live working ledger are also kept in
your always-on rules file (~/.cursor/rules/hippocampus.mdc) under the
HIPPOCAMPUS marker blocks."""


def _normalize_event(event: str) -> str:
    norm = (event or "").strip().lower().replace("_", "-")
    return _EVENT_ALIASES.get(norm, norm)


def _fallback_for(norm_event: str) -> str:
    if norm_event == "cursor-before-submit":
        return '{"continue": true}'
    if norm_event == "before-agent-start":
        return ""
    return "{}"


def _protocol_for(client: str, norm_event: str) -> str:
    if client == "antigravity":
        return f"{_PROTOCOL_BODY}\n\n{_PROTOCOL_FOOTER_ANTIGRAVITY}"
    if client == "cursor" or norm_event == "cursor-session-start":
        return f"{_PROTOCOL_CURSOR_BODY}\n\n{_PROTOCOL_FOOTER_CURSOR}"
    return f"{_PROTOCOL_BODY}\n\n{_PROTOCOL_FOOTER_DEFAULT}"


def _claude_hook_output(hook_event_name: str, ctx: str) -> str:
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": hook_event_name,
            "additionalContext": ctx,
        },
        "additionalContext": ctx,
    })


def _parse_json_payload(raw: str) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _bootstrap() -> None:
    from hippocampus import config
    from hippocampus.storage import db as sdb
    from hippocampus.sync import obsidian_mirror

    config.ensure_dirs()
    sdb.init_db()
    obsidian_mirror.bootstrap_hooks()


def _build_context(*, client: str, query: str | None = None, event: str | None = None) -> str:
    from hippocampus import config
    from hippocampus.clients import hook_context

    build_fn = getattr(hook_context, "build_context", None)
    if callable(build_fn):
        if query is None:
            return build_fn(client=client, event=event)
        return build_fn(client=client, query=query, event=event)

    settings = config.all_settings()
    return hook_context.render_context(
        client=client,
        query=query,
        include_working=bool(settings.get("hook_inject_working", True)),
        include_fragments=bool(settings.get("hook_inject_fragments", True)),
        fragment_limit=int(settings.get("hook_fragment_limit", 5)),
        char_budget=int(settings.get("hook_inject_budget_chars", 3500)),
        event_name=event,
    )


def _refresh_rules_files(client: str) -> None:
    """Best-effort refresh of on-disk rules blocks on compaction."""
    from hippocampus.clients import injector

    injector.inject_all(only=[client], commit=True)


def _record_user_prompt(
    prompt: str,
    *,
    client: str,
    source_event: str,
    ask_text: str,
) -> None:
    """Best-effort transcript log, working-ledger ask, and autoremember."""
    from hippocampus.dynamics.autoremember import is_envelope
    from hippocampus.mcp import tools

    if not prompt or is_envelope(prompt):
        return

    prompt_logged = False
    try:
        res = tools.log_transcript(
            role="user",
            content=prompt,
            source_event=source_event,
            client=client,
        )
        prompt_logged = bool(isinstance(res, dict) and res.get("logged"))
    except Exception:
        log.debug("hook transcript log failed", exc_info=True)

    prev_flag = os.environ.get("HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED")
    try:
        if prompt_logged:
            os.environ["HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED"] = "1"
        else:
            os.environ.pop("HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED", None)
        tools.log_progress(kind="ask", content=ask_text, client=client)
    except Exception:
        log.debug("hook progress log ask failed", exc_info=True)
    finally:
        if prev_flag is None:
            os.environ.pop("HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED", None)
        else:
            os.environ["HIPPOCAMPUS_TRANSCRIPT_PROMPT_LOGGED"] = prev_flag

    try:
        tools.auto_remember(prompt, client=client)
    except Exception:
        log.debug("hook auto_remember failed", exc_info=True)


def _is_duplicate_antigravity_turn(data: dict[str, Any], prompt: str) -> bool:
    """Skip repeated Antigravity PreInvocation calls within the same user turn."""
    conv_id = str(data.get("conversationId") or "").strip()
    if not conv_id:
        return False

    inv_num = data.get("invocationNum")
    init_steps = data.get("initialNumSteps")
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]

    try:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        tmp_root = os.environ.get("TMPDIR") or tempfile.gettempdir()
        state_dir = Path(tmp_root) / f"hippo-ag-turns-{uid}"
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        safe_cid = re.sub(r"[^A-Za-z0-9_.-]+", "_", conv_id)[:80]
        state_path = state_dir / f"{safe_cid}.json"

        prev: dict[str, Any] = {}
        if state_path.exists():
            with state_path.open(encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    prev = loaded

        same_prompt = prev.get("hash") == prompt_hash
        if same_prompt and (
            (not isinstance(inv_num, bool) and isinstance(inv_num, int) and inv_num > 0)
            or (init_steps is not None and prev.get("initialNumSteps") == init_steps)
        ):
            return True

        with state_path.open("w", encoding="utf-8") as f:
            json.dump({"hash": prompt_hash, "initialNumSteps": init_steps}, f)
    except Exception:
        return False
    return False


def _apply_client_env(norm_event: str, client: str, data: dict[str, Any]) -> None:
    os.environ["HIPPOCAMPUS_CLIENT"] = client

    if client == "antigravity" or norm_event == "pre-invocation":
        ag_cwd = str(data.get("cwd") or "").strip()
        if not ag_cwd:
            roots = data.get("workspacePaths")
            if isinstance(roots, list) and roots:
                ag_cwd = str(roots[0] or "").strip()
        if ag_cwd:
            os.environ["HIPPOCAMPUS_CWD"] = ag_cwd

    if client == "cursor" or norm_event in ("cursor-session-start", "cursor-before-submit"):
        roots = data.get("workspace_roots")
        if isinstance(roots, list) and roots:
            ws = str(roots[0] or "").strip()
            if ws:
                os.environ["WORKSPACE_FOLDER_PATHS"] = ws

    if client == "claude-code":
        sid = str(data.get("session_id") or "").strip() or (
            os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
        ).strip()
        if sid:
            os.environ["HIPPOCAMPUS_SESSION_KEY"] = f"cc-{sid}"
            if os.environ.get("HIPPOCAMPUS_CLAUDE_PID"):
                from hippocampus.storage import sessions

                sessions.bind_parent_pid()


def _dispatch(
    norm_event: str,
    *,
    client: str,
    stdin_text: str | None,
    fallback: str,
) -> str:
    clean_client = (client or os.environ.get("HIPPOCAMPUS_CLIENT") or "devin").strip().lower() or "devin"
    if stdin_text is None:
        try:
            stdin_text = sys.stdin.read()
        except OSError:
            stdin_text = ""

    is_plain_stdin = norm_event == "before-agent-start"
    data = {} if is_plain_stdin else _parse_json_payload(stdin_text)
    _apply_client_env(norm_event, clean_client, data)

    if norm_event in ("session-start", "cursor-session-start"):
        from hippocampus.storage import sessions

        _bootstrap()
        sessions.ensure_session(clean_client)
        protocol = _protocol_for(clean_client, norm_event)
        live = (_build_context(client=clean_client, event="SessionStart") or "").strip()
        ctx = f"{protocol}\n\n---\n\n{live}" if live else protocol
        if clean_client == "antigravity":
            return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]})
        if clean_client == "cursor" or norm_event == "cursor-session-start":
            return json.dumps({"additional_context": ctx})
        return _claude_hook_output("SessionStart", ctx)

    if norm_event == "user-prompt-submit":
        from hippocampus.dynamics.autoremember import is_envelope

        _bootstrap()
        prompt = str(data.get("prompt") or "").strip()
        query: str | None = None
        if prompt and not is_envelope(prompt):
            ask_text = prompt[:500]
            query = ask_text
            _record_user_prompt(
                prompt,
                client=clean_client,
                source_event="UserPromptSubmit",
                ask_text=ask_text,
            )
        ctx = (_build_context(client=clean_client, query=query, event="UserPromptSubmit") or "").strip()
        return _claude_hook_output("UserPromptSubmit", ctx) if ctx else "{}"

    if norm_event == "pre-invocation":
        prompt = str(data.get("lastUserInput") or data.get("prompt") or "").strip()
        if not prompt:
            return "{}"
        if _is_duplicate_antigravity_turn(data, prompt):
            return "{}"

        from hippocampus.dynamics.autoremember import is_envelope

        _bootstrap()
        ask_text = prompt[:500].replace("\n", " ")
        query: str | None = None
        if not is_envelope(prompt):
            query = ask_text
            _record_user_prompt(
                prompt,
                client=clean_client,
                source_event="PreInvocation",
                ask_text=ask_text,
            )
        ctx = (_build_context(client=clean_client, query=query, event="PreInvocation") or "").strip()
        if not ctx:
            return "{}"
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]})

    if norm_event == "post-compaction":
        _bootstrap()
        summary = str(data.get("summary") or "").strip()[:2000]
        try:
            _refresh_rules_files(clean_client)
        except Exception:
            log.debug("post-compaction rules refresh failed", exc_info=True)
        ctx = (_build_context(client=clean_client, query=summary or None, event="PostCompaction") or "").strip()
        return _claude_hook_output("PostCompaction", ctx) if ctx else "{}"

    if norm_event == "cursor-before-submit":
        prompt = str(data.get("prompt") or "").strip()
        if prompt:
            _bootstrap()
            _record_user_prompt(
                prompt,
                client=clean_client,
                source_event="BeforeSubmitPrompt",
                ask_text=prompt[:500],
            )
        return '{"continue": true}'

    if norm_event == "before-agent-start":
        from hippocampus.dynamics.autoremember import is_envelope

        _bootstrap()
        prompt = stdin_text.strip()
        query: str | None = None
        if prompt and not is_envelope(prompt):
            query = prompt
            _record_user_prompt(
                prompt,
                client=clean_client,
                source_event="BeforeAgentStart",
                ask_text=prompt[:500],
            )
        return (_build_context(client=clean_client, query=query, event="BeforeAgentStart") or "").strip()

    return fallback


def run(event: str, *, client: str, stdin_text: str | None = None) -> str:
    """Execute one lifecycle hook event and return its stdout payload."""
    norm_event = _normalize_event(event)
    fallback = _fallback_for(norm_event)

    if os.environ.get("HIPPOCAMPUS_DISABLE") == "1" or os.environ.get("TE_SIDECALL") == "1":
        return fallback

    try:
        return _dispatch(norm_event, client=client, stdin_text=stdin_text, fallback=fallback)
    except Exception:
        log.debug("hook runner failed for event=%s client=%s", norm_event, client, exc_info=True)
        return fallback
