"""CLI commands for working-memory sessions, progress, handoff, transcripts, context, and autoremember."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

import click

from hippocampus import config
from hippocampus.cli.common import _bootstrap, _echo_json


@click.group("session")
def session_group() -> None:
    """Per-client session management."""


@session_group.command("start")
@click.option("--client", "-c", required=True, help="Client name (devin, claude-code, ...)")
@click.option("--session-key", default=None, help="Override derived context key")
@click.option("--new", "force_new", is_flag=True, help="Force a fresh session instead of reusing the active context session")
def session_start(client: str, session_key: Optional[str], force_new: bool) -> None:
    _bootstrap()
    from hippocampus.storage import sessions

    sessions.bind_parent_pid()
    sid = (
        sessions.rotate(client, session_key=session_key)
        if force_new
        else sessions.ensure_session(client, session_key=session_key)
    )
    click.echo(sid)


@session_group.command("end")
@click.option("--client", "-c", required=True)
@click.option("--session-key", default=None, help="Override derived context key")
def session_end(client: str, session_key: Optional[str]) -> None:
    _bootstrap()
    from hippocampus.storage import sessions

    sid = sessions.current_session_id(client, session_key=session_key, open_if_missing=False)
    sessions.close_session(sid)
    click.echo(f"closed {sid}")


@session_group.command("status")
@click.option("--client", "-c", required=False)
@click.option("--session-key", default=None, help="Override derived context key when --client is set")
def session_status(client: Optional[str], session_key: Optional[str]) -> None:
    _bootstrap()
    from hippocampus.clients.registry import CLIENTS
    from hippocampus.storage import sessions

    names = [client] if client else [c.name for c in CLIENTS]
    for n in names:
        if n is None:
            continue
        if client:
            key = sessions.derive_session_key(session_key)
            try:
                sid = sessions.current_session_id(n, session_key=key, open_if_missing=False)
                click.echo(f"{n}[{key}]: {sid}")
            except RuntimeError:
                click.echo(f"{n}[{key}]: <no session>")
            continue

        client_dir = config.SESSION_POINTER_DIR / n
        legacy = config.SESSION_POINTER_DIR / f"{n}.id"
        printed = False
        if client_dir.exists():
            for ptr in sorted(client_dir.glob("*.id")):
                key = ptr.name[:-3] if ptr.name.endswith(".id") else ptr.stem
                click.echo(f"{n}[{key}]: {ptr.read_text().strip()}")
                printed = True
        if legacy.exists():
            click.echo(f"{n}[legacy]: {legacy.read_text().strip()}")
            printed = True
        if not printed:
            click.echo(f"{n}: <no session>")


@click.group("progress")
def progress_group() -> None:
    """Working-memory ledger — the per-session asks/dones/decisions."""


@progress_group.command("log")
@click.argument("kind", type=click.Choice(["goal", "ask", "done", "blocker", "decision", "next", "note"]))
@click.argument("content")
@click.option("--details", default=None)
@click.option("--client", "-c", default=None, help="Override HIPPOCAMPUS_CLIENT")
def progress_log(kind: str, content: str, details: Optional[str], client: Optional[str]) -> None:
    """Append one working-memory entry. Refreshes the WORKING block for that client."""
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    if kind == "ask":
        from hippocampus.dynamics.autoremember import is_envelope

        if is_envelope(content):
            _echo_json({"logged": False, "reason": "envelope"})
            return
    from hippocampus.mcp import tools

    out = tools.log_progress(kind=kind, content=content, details=details)
    _echo_json(out)


@progress_group.command("show")
@click.option("--client", "-c", default=None)
@click.option("--full/--recent", default=False)
def progress_show(client: Optional[str], full: bool) -> None:
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.get_progress(client=client, full=full)
    _echo_json(out)


@progress_group.command("end")
@click.option("--distill/--no-distill", default=False, help="Store a long-term fragment summarising the session")
@click.option("--summary", default=None)
@click.option("--tag", "tags", multiple=True)
@click.option("--client", "-c", default=None)
def progress_end(distill: bool, summary: Optional[str], tags: tuple, client: Optional[str]) -> None:
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.end_progress(distill_to_fragment=distill, summary=summary, tags=list(tags), client=client)
    _echo_json(out)


@progress_group.command("clear")
@click.option("--confirm", is_flag=True, help="Actually drop the entries (without this flag it's a preview)")
@click.option("--client", "-c", default=None)
def progress_clear(confirm: bool, client: Optional[str]) -> None:
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.storage import ledger as ledger_store, sessions

    client_name = (client or os.environ.get("HIPPOCAMPUS_CLIENT", "cli")).lower()
    try:
        sid = sessions.current_session_id(client_name, open_if_missing=False)
    except RuntimeError:
        click.echo(f"{client_name}: no active session")
        return
    if not confirm:
        entries = ledger_store.current_entries(sid)
        click.echo(f"{client_name}: session {sid} has {len(entries)} entries (pass --confirm to delete)")
        return
    n = ledger_store.delete_session_ledger(sid)
    click.echo(f"{client_name}: deleted {n} entries from session {sid}")


@progress_group.command("undo")
@click.option("--client", "-c", default=None)
def progress_undo(client: Optional[str]) -> None:
    """Remove the most recent ledger entry for the calling client."""
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.undo_last_entry(client=client)
    _echo_json(out)


@click.command("handoff")
@click.option("--client", "-c", default=None, help="Override HIPPOCAMPUS_CLIENT")
@click.option("--path-only", is_flag=True, help="Print only the handoff file path")
def handoff_cmd(client: Optional[str], path_only: bool) -> None:
    """Show the current (or most recent) session's handoff document."""
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.get_handoff(client=client)
    if path_only:
        click.echo(out.get("path") or "")
        return
    if out.get("content"):
        click.echo(out["content"])
    else:
        _echo_json(out)


@click.group("transcript")
def transcript_group() -> None:
    """Raw/visible session transcript history."""


@transcript_group.command("log")
@click.argument("role", type=click.Choice(["user", "assistant", "assistant_summary", "reasoning_summary", "system", "tool"]))
@click.argument("content", required=False)
@click.option("--stdin", "read_stdin", is_flag=True, help="Read content from stdin")
@click.option("--source-event", default=None)
@click.option("--client", "-c", default=None)
def transcript_log(role: str, content: Optional[str], read_stdin: bool, source_event: Optional[str], client: Optional[str]) -> None:
    """Append one transcript row for the current session context."""
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    if read_stdin or content is None:
        content = sys.stdin.read()
    if role == "user":
        from hippocampus.dynamics.autoremember import is_envelope

        if is_envelope(content or ""):
            _echo_json({"logged": False, "reason": "envelope"})
            return
    from hippocampus.mcp import tools

    out = tools.log_transcript(
        role=role,
        content=content or "",
        source_event=source_event,
        client=client,
    )
    _echo_json(out)


@transcript_group.command("show")
@click.option("--client", "-c", default=None)
@click.option("--limit", default=200, show_default=True)
def transcript_show(client: Optional[str], limit: int) -> None:
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.get_transcript(client=client, limit=limit)
    _echo_json(out)


@transcript_group.command("export")
@click.argument("path", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--client", "client_name", default=None)
def transcript_export(path: Path, client_name: Optional[str]) -> None:
    """Export transcript rows as JSON Lines."""
    _bootstrap()
    from hippocampus.storage import transcript as transcript_store

    entries = transcript_store.all_entries(client=client_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n" for entry in entries)
    path.write_text(payload, encoding="utf-8")
    path.chmod(0o600)
    click.echo(json.dumps({"path": str(path), "count": len(entries)}, indent=2))


@transcript_group.command("purge")
@click.option("--client", "client_name", default=None)
@click.option("--older-than-days", type=click.IntRange(min=0), default=None)
@click.option("--all", "purge_all", is_flag=True)
def transcript_purge(
    client_name: Optional[str],
    older_than_days: Optional[int],
    purge_all: bool,
) -> None:
    """Delete transcript rows by age or explicitly all."""
    _bootstrap()
    from hippocampus.storage import transcript as transcript_store

    if not purge_all and older_than_days is None:
        older_than_days = int(config.get_setting("transcript_retention_days") or 30)
    deleted = transcript_store.purge(
        client=client_name,
        older_than_days=None if purge_all else older_than_days,
    )
    click.echo(json.dumps({"deleted": deleted}, indent=2))


@click.command("context")
@click.option("--client", "-c", required=True, help="Client name (devin, claude-code, ...)")
@click.option("--query", "-q", default=None, help="Recall query (e.g. the user prompt or compaction summary)")
@click.option("--no-working", is_flag=True, help="Skip the live working ledger")
@click.option("--no-fragments", is_flag=True, help="Skip the top long-term fragments")
@click.option("--fragment-limit", type=int, default=None)
@click.option("--budget", type=int, default=None, help="Char budget for the rendered payload")
@click.option("--event", default=None, help="Hook event name for provenance (SessionStart, ...)")
def context_cmd(
    client: str,
    query: Optional[str],
    no_working: bool,
    no_fragments: bool,
    fragment_limit: Optional[int],
    budget: Optional[int],
    event: Optional[str],
) -> None:
    """Render a plain-markdown context payload for lifecycle hooks.

    Emits the live working ledger + top long-term fragments, intended for
    `hookSpecificOutput.additionalContext` in SessionStart / UserPromptSubmit
    / PostCompaction hooks. Output is text, not JSON — the hook script wraps
    it in the right JSON envelope per event.
    """
    os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.clients import hook_context
    from hippocampus.storage import sessions

    sessions.bind_parent_pid()

    settings = config.all_settings()
    payload = hook_context.render_context(
        client=client,
        query=query,
        include_working=(not no_working) and bool(settings.get("hook_inject_working", True)),
        include_fragments=(not no_fragments) and bool(settings.get("hook_inject_fragments", True)),
        fragment_limit=int(fragment_limit if fragment_limit is not None else settings.get("hook_fragment_limit", 5)),
        char_budget=int(budget if budget is not None else settings.get("hook_inject_budget_chars", 3500)),
        event_name=event,
    )
    sys.stdout.write(payload)


@click.command("autoremember")
@click.argument("prompt", required=False)
@click.option("--client", "-c", default="cli", help="Client name (devin, claude-code, ...)")
@click.option("--stdin", is_flag=True, help="Read the prompt from stdin instead of argv")
@click.option("--quiet", is_flag=True, help="Only emit the fragment id on success, nothing on no-op")
def autoremember_cmd(prompt: Optional[str], client: str, stdin: bool, quiet: bool) -> None:
    """Scan a user prompt for autoremember triggers and persist if found.

    Triggers: remember, always, never, don't forget, from now on, next time,
    add to (global) rules, keep in mind, make sure you. Designed to be wired
    into the UserPromptSubmit hook so the AI's "user told me to always X"
    moments become durable fragments automatically.
    """
    if stdin or prompt is None:
        prompt = sys.stdin.read()
    os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.auto_remember(prompt or "", client=client)
    if quiet:
        if out.get("remembered"):
            click.echo(out["fragment"]["id"])
        return
    click.echo(json.dumps(out, indent=2))


def register(cli: click.Group) -> None:
    """Register working-memory commands on the root CLI group."""
    for cmd in (
        session_group,
        progress_group,
        handoff_cmd,
        transcript_group,
        context_cmd,
        autoremember_cmd,
    ):
        cli.add_command(cmd)
