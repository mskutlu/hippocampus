"""CLI commands for agent-to-agent (A2A) messaging."""

from __future__ import annotations

import os
import sys

import click

from hippocampus.cli.common import _bootstrap, _echo_json


@click.group("a2a")
def a2a_group() -> None:
    """Agent-to-agent messaging: pause/resume, audit, peer policy, memory quarantine."""


def _mailbox_call(method: str, route: str) -> dict:
    from hippocampus.a2a import client as a2a_client
    from hippocampus.a2a.store import A2AError

    try:
        return a2a_client.Mailbox()._call(method, route)
    except A2AError as exc:
        raise click.ClickException(f"{exc.status} {exc.reason}")


@a2a_group.command("pause")
def a2a_pause() -> None:
    """Stop all A2A delivery and sends (hub, or the local store without sync)."""
    _echo_json(_mailbox_call("POST", "/v1/a2a/pause"))


@a2a_group.command("resume")
def a2a_resume() -> None:
    _echo_json(_mailbox_call("POST", "/v1/a2a/resume"))


@a2a_group.command("audit")
@click.option("--limit", default=50, show_default=True)
@click.option("--local", is_flag=True, help="This device's store (quarantine events) instead of the hub")
def a2a_audit(limit: int, local: bool) -> None:
    from hippocampus.a2a import store

    _echo_json(
        store.audit(store.db_path(), limit)
        if local
        else _mailbox_call("GET", f"/v1/a2a/audit?limit={int(limit)}")["audit"]
    )


@a2a_group.group("policy")
def a2a_policy() -> None:
    """Per-peer policy: `answer` (default, tools locked down), `act` (trusted peer) or `block` (never delivered)."""


@a2a_policy.command("set")
@click.argument("address")
@click.argument("value", type=click.Choice(["answer", "act", "block"]))
def a2a_policy_set(address: str, value: str) -> None:
    """ADDRESS is `client@device` (any session) or `client@device/session`."""
    from hippocampus.a2a import policy

    policy.set_for(address, value)
    _echo_json(policy.table())


@a2a_policy.command("list")
def a2a_policy_list() -> None:
    from hippocampus.a2a import policy

    _echo_json(policy.table())


@a2a_group.group("quarantine")
def a2a_quarantine() -> None:
    """remember() calls made while answering a peer; nothing reaches memory until approved."""


@a2a_quarantine.command("list")
def a2a_quarantine_list() -> None:
    from hippocampus.a2a import store

    _echo_json(store.quarantine_list(store.db_path()))


@a2a_quarantine.command("approve")
@click.argument("qid")
def a2a_quarantine_approve(qid: str) -> None:
    """Store it via the normal remember path (it syncs from then on), then drop the quarantine row."""
    _bootstrap()
    from hippocampus.a2a import store
    from hippocampus.mcp import tools

    row = store.quarantine_get(store.db_path(), qid)
    if row is None:
        raise click.ClickException(f"no quarantined item {qid}")
    out = tools.remember(**row["args"])
    if not out.get("stored"):
        raise click.ClickException(
            f"not stored ({out.get('reason')}); `hippo a2a quarantine reject {qid}` drops it"
        )
    store.quarantine_resolve(store.db_path(), qid, "quarantine_approve", out["fragment"]["id"])
    _echo_json(out)


@a2a_quarantine.command("reject")
@click.argument("qid")
def a2a_quarantine_reject(qid: str) -> None:
    from hippocampus.a2a import store

    if not store.quarantine_resolve(store.db_path(), qid, "quarantine_reject"):
        raise click.ClickException(f"no quarantined item {qid}")
    click.echo(f"rejected {qid}")


@a2a_group.command("alias")
@click.option("--install", "mode", flag_value="install", help="Append the shell function (marked block) to your shell rc")
@click.option("--uninstall", "mode", flag_value="uninstall", help="Remove the marked block")
def a2a_alias(mode: str | None) -> None:
    """Print (or install) a `claude` shell function that adds `--channels plugin:hippocampus@hippocampus`."""
    from hippocampus.a2a import alias

    if mode is None:
        click.echo(alias.BLOCK, nl=False)
        return
    rc = alias.rc_file()
    changed = alias.install(rc) if mode == "install" else alias.uninstall(rc)
    click.echo(f"[{'~' if changed else '='}] {mode} {rc}" + ("" if changed else " (nothing to change)"))
    if changed:
        click.echo("Open a new shell (or `source` the file) to pick it up.")


@a2a_group.command("responder", context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def a2a_responder(args: tuple[str, ...]) -> None:
    """Run this device's A2A responder: `claude` with the hippocampus channel and HIPPOCAMPUS_A2A_RESPONDER=1.

    While one runs, device-level messages (client@device) go only to it, never to your work sessions.
    Keep it idle in a spare terminal/tmux pane. Extra ARGS are passed to claude.
    """
    from hippocampus.a2a import alias

    os.execvpe("claude", ["claude", *args, *alias.CHANNELS], {**os.environ, "HIPPOCAMPUS_A2A_RESPONDER": "1"})


@a2a_group.command("hook", hidden=True)
@click.argument("event", type=click.Choice(["pretooluse", "stop", "prompt"]))
def a2a_hook(event: str) -> None:
    """Claude Code hook entry (fallback when the guard script can't find its Python)."""
    from hippocampus.a2a import guard

    sys.exit(guard.main([event]))


def register(cli: click.Group) -> None:
    """Register A2A commands on the root CLI group."""
    cli.add_command(a2a_group)
