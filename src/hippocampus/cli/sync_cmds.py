"""CLI commands for cross-device memory synchronization."""

from __future__ import annotations

import json
import sys

import click

from hippocampus.cli.common import _bootstrap


@click.group(name="sync", invoke_without_command=True)
@click.option("--quiet", is_flag=True, help="Exit 0 on network errors (for the periodic job)")
@click.pass_context
def sync_group(ctx: click.Context, quiet: bool) -> None:
    """Push local memory to the sync server and pull other devices' changes (V11)."""
    if ctx.invoked_subcommand is not None:
        return
    _bootstrap()
    from hippocampus.sync import client as sync_client

    try:
        out = sync_client.sync(quiet=quiet)
    except sync_client.SyncError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(out, indent=2))
    if not out.get("ok") and not quiet:
        sys.exit(1)


@sync_group.command("status")
def sync_status_cmd() -> None:
    """Device id, server, last successful sync, pending ops, last error."""
    _bootstrap()
    from hippocampus.sync import client as sync_client

    click.echo(json.dumps(sync_client.status(), indent=2))


@sync_group.command("token")
@click.option("--show", is_flag=True, help="Print the existing server token instead of generating")
def sync_token_cmd(show: bool) -> None:
    """Generate (or show) the server-side bearer token."""
    _bootstrap()
    from hippocampus.sync import server as sync_server

    if show:
        click.echo(sync_server.server_token())
        return
    click.echo(sync_server.generate_token())


@sync_group.command("keygen")
def sync_keygen_cmd() -> None:
    """Generate a new 256-bit client-side E2E sync encryption key."""
    from hippocampus.sync import crypto

    click.echo(crypto.generate_key())


@sync_group.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=7879, show_default=True)
def sync_serve_cmd(host: str, port: int) -> None:
    """Run the sync oplog server (needs the `web` extra)."""
    _bootstrap()
    from hippocampus.sync import server as sync_server

    try:
        sync_server.run(host=host, port=port)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc


@sync_group.group("device")
def sync_device_group() -> None:
    """Manage per-device bearer tokens on the sync server."""


@sync_device_group.command("add")
@click.argument("device")
def sync_device_add_cmd(device: str) -> None:
    """Issue or rotate a bearer token for DEVICE."""
    _bootstrap()
    from hippocampus.sync import server as sync_server

    try:
        tok = sync_server.add_device_token(sync_server.oplog_path(), device)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps({"device": device, "token": tok}, indent=2))


@sync_device_group.command("list")
def sync_device_list_cmd() -> None:
    """List registered per-device tokens."""
    _bootstrap()
    from hippocampus.sync import server as sync_server

    click.echo(json.dumps(sync_server.list_device_tokens(sync_server.oplog_path()), indent=2))


@sync_device_group.command("revoke")
@click.argument("device")
def sync_device_revoke_cmd(device: str) -> None:
    """Revoke the bearer token for DEVICE."""
    _bootstrap()
    from hippocampus.sync import server as sync_server

    ok = sync_server.revoke_device_token(sync_server.oplog_path(), device)
    click.echo(json.dumps({"device": device, "revoked": ok}, indent=2))


def register(cli: click.Group) -> None:
    """Register sync commands on the root CLI group."""
    cli.add_command(sync_group)
