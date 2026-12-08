"""CLI commands for client registration, injection, hooks, hook runner, and Web UI."""

from __future__ import annotations

import json
from typing import Optional

import click

from hippocampus import config
from hippocampus.cli.common import _bootstrap


@click.command("register")
@click.argument("client", required=False, type=click.Choice(["claude-code"]))
@click.option(
    "--plugin/--no-plugin",
    default=None,
    help="claude-code only: use the hippocampus plugin's MCP server instead of the user-scope entry",
)
def register_cmd(client: str | None, plugin: bool | None) -> None:
    """Register Hippocampus MCP server in every client's config."""
    _bootstrap()
    from hippocampus.clients import mcp_config

    if plugin is not None:
        if client != "claude-code":
            raise click.UsageError("--plugin/--no-plugin needs the `claude-code` argument")
        changed, msg = mcp_config.set_claude_code_plugin(plugin)
        click.echo(f"[{'~' if changed else '='}] {msg}")
        return
    for name, changed, msg in mcp_config.register_all():
        if client and name != client:
            continue
        flag = "+" if changed else "="
        click.echo(f"[{flag}] {msg}")


@click.command("unregister")
def unregister_cmd() -> None:
    """Remove Hippocampus MCP server from every client's config."""
    _bootstrap()
    from hippocampus.clients.mcp_config import unregister
    from hippocampus.clients.registry import CLIENTS

    for spec in CLIENTS:
        changed, msg = unregister(spec)
        flag = "-" if changed else "="
        click.echo(f"[{flag}] {msg}")


@click.command("inject")
@click.option("--limit", default=None, type=int, help="top-N (default: rules_fragment_limit setting)")
@click.option("--only", multiple=True, help="Only inject into these clients (repeatable)")
@click.option("--dry-run/--commit", default=False)
@click.option("--no-sync", is_flag=True, help="Skip the device sync that follows inject when sync_enabled")
def inject_cmd(limit: Optional[int], only: tuple, dry_run: bool, no_sync: bool) -> None:
    """Regenerate the top-N block AND the working-memory block in every client.

    When `sync_enabled`, also pushes/pulls device sync afterwards (the 10-minute
    inject job is the only scheduled sync trigger; MCP tools never sync).
    """
    _bootstrap()
    if bool(config.get_setting("sync_enabled")) and not dry_run and not no_sync:
        try:
            from hippocampus.sync import client as sync_client

            out = sync_client.sync(quiet=True)
            click.echo("sync: " + ("ok" if out.get("ok") else f"failed ({out.get('error')})"))
        except Exception as exc:  # noqa: BLE001
            click.echo(f"sync: failed ({exc})")

    from hippocampus.clients import injector

    res = injector.inject_all(limit=limit, only=only, commit=not dry_run)
    click.echo(f"canonical: {res['canonical']} ({res['fragments']} fragments)")
    for item in res["clients"]:
        click.echo(item["message"])


@click.command("strip-blocks")
def strip_blocks_cmd() -> None:
    """Remove BOTH Hippocampus marker blocks from every client's rules file."""
    _bootstrap()
    from hippocampus.clients.injector import remove_block, remove_working_block
    from hippocampus.clients.registry import CLIENTS

    for spec in CLIENTS:
        if not spec.rules_path.exists():
            click.echo(f"[.] {spec.name}: no rules file")
            continue
        a = remove_block(spec.rules_path)
        b = remove_working_block(spec.rules_path)
        flag = "-" if (a or b) else "="
        click.echo(f"[{flag}] {spec.name}: long={a} working={b} ({spec.rules_path})")


@click.command("install-hooks")
def install_hooks_cmd() -> None:
    """Install SessionStart + UserPromptSubmit hooks into Devin + Claude Code.

    These hooks auto-open a Hippocampus session on start-up and log every
    user message as kind='ask' — so the AI never has to remember to call
    log_progress for asks. Run once; installs are idempotent.
    """
    _bootstrap()
    from hippocampus.clients.hooks import install_all

    click.echo(json.dumps(install_all(), indent=2))


@click.command("uninstall-hooks")
def uninstall_hooks_cmd() -> None:
    """Remove Hippocampus hook entries from every client's config.

    Leaves any other hooks in those configs alone.
    """
    _bootstrap()
    from hippocampus.clients.hooks import uninstall_all

    click.echo(json.dumps(uninstall_all(), indent=2))


@click.command("hooks-status")
def hooks_status_cmd() -> None:
    """Report which clients have the auto-trigger hooks installed."""
    _bootstrap()
    from hippocampus.clients.hooks import status

    click.echo(json.dumps(status(), indent=2))


@click.command("hook")
@click.argument("event")
@click.option("--client", "-c", required=True, help="Client name (devin, claude-code, antigravity, ...)")
def hook_cmd(event: str, client: str) -> None:
    """Execute a client lifecycle hook event and emit its JSON response."""
    from hippocampus.clients import hook_runner

    click.echo(hook_runner.run(event, client=client))


@click.command("web")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=7878, show_default=True)
@click.option("--no-browser", is_flag=True, help="Don't auto-open the browser")
def web_cmd(host: str, port: int, no_browser: bool) -> None:
    """Start the Hippocampus browser UI."""
    _bootstrap()
    try:
        from hippocampus.web.server import run
    except RuntimeError as e:
        raise click.ClickException(str(e))
    try:
        run(host=host, port=port, open_browser=not no_browser)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def register(cli: click.Group) -> None:
    """Register client, hook, and web UI commands on the root CLI group."""
    for cmd in (
        register_cmd,
        unregister_cmd,
        inject_cmd,
        strip_blocks_cmd,
        install_hooks_cmd,
        uninstall_hooks_cmd,
        hooks_status_cmd,
        hook_cmd,
        web_cmd,
    ):
        cli.add_command(cmd)
