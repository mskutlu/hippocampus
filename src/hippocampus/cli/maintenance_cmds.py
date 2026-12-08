"""CLI commands for setup, health checks, maintenance, projects, backups, config, and embeddings."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import click

from hippocampus import config
from hippocampus.cli.common import MISS_MARK, OK_MARK, _bootstrap, _echo_json


@click.command("init")
def init_cmd() -> None:
    """Create runtime dirs, initialise the DB, install mirror hooks."""
    _bootstrap()
    click.echo(f"{OK_MARK} Hippocampus home: {config.HIPPOCAMPUS_HOME}")
    click.echo(f"{OK_MARK} DB:               {config.DB_PATH}")
    click.echo(f"{OK_MARK} Vault mirror:     {config.FRAGMENTS_DIR}")
    click.echo("Next steps:")
    click.echo("  hippo register         # wire MCP server into all AI clients")
    click.echo("  hippo inject           # generate the auto-inject block")
    click.echo("  bash scripts/install.sh  # install launchd agent for decay + inject")


@click.command("doctor")
@click.option("--fix", is_flag=True, help="Run safe one-command remediation (DB, mirror, embeddings, client rules)")
def doctor_cmd(fix: bool) -> None:
    """Health check across DB, vault, clients, and daemon."""
    _bootstrap()

    if fix:
        from hippocampus import maintenance

        res = maintenance.doctor_fix()
        _echo_json(res)
        if not res.get("ok", True):
            sys.exit(1)
        return

    from hippocampus.clients import mcp_config as mcp_cfg
    from hippocampus.clients.registry import CLIENTS
    from hippocampus.storage import fragments as F

    ok = []
    warn = []

    try:
        n = F.count()
        ok.append(f"SQLite OK ({n} fragments) at {config.DB_PATH}")
    except Exception as e:  # noqa: BLE001
        warn.append(f"SQLite FAIL: {e}")

    if config.FRAGMENTS_DIR.exists():
        mirror_count = len(list(config.FRAGMENTS_DIR.glob("*.md")))
        ok.append(f"Vault mirror OK ({mirror_count} files) at {config.FRAGMENTS_DIR}")
    else:
        warn.append(f"Vault mirror MISSING: {config.FRAGMENTS_DIR}")

    if config.INJECTION_FILE.exists():
        ok.append(f"Injection file OK at {config.INJECTION_FILE}")
    else:
        warn.append("Injection file MISSING (run `hippo inject`)")

    from hippocampus.clients.injector import config as _c  # noqa: F401

    for spec in CLIENTS:
        rules_text = spec.rules_path.read_text(encoding="utf-8") if spec.rules_path.exists() else ""
        long_ok = config.INJECTION_MARKER_START in rules_text
        working_ok = (config.WORKING_MARKER_START in rules_text) if spec.rules_working_block else True
        plugin_mode = spec.name == "claude-code" and bool(config.get_setting("claude_code_plugin"))
        mcp_ok = mcp_cfg.claude_code_plugin_installed() if plugin_mode else mcp_cfg.is_registered(spec)
        badge_long = OK_MARK if long_ok else MISS_MARK
        badge_work = (OK_MARK if working_ok else MISS_MARK) if spec.rules_working_block else "n/a"
        badge_mcp = OK_MARK if mcp_ok else MISS_MARK
        if plugin_mode:
            badge_mcp = "plugin" if mcp_ok else f"{MISS_MARK} (plugin not installed)"
        target = "ok" if long_ok and working_ok and mcp_ok else "warn"
        line = f"{spec.label:<14} long:{badge_long} working:{badge_work} mcp:{badge_mcp}  ({spec.rules_path})"
        (ok if target == "ok" else warn).append(line)

    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / "com.hippocampus.daemon.plist"
        if plist_path.exists():
            ok.append(f"launchd plist OK at {plist_path}")
        else:
            warn.append("launchd plist MISSING (run scripts/install.sh to install)")

    settings = config.all_settings()
    ok.append(
        f"settings: working_block_mode={settings['working_block_mode']}, "
        f"auto_end_idle_minutes={settings['auto_end_idle_minutes']}, "
        f"semantic_weight={settings['semantic_weight']}, "
        f"wiki_enabled={settings['wiki_enabled']}"
    )

    try:
        from hippocampus.wiki import storage as wiki_storage

        projects = wiki_storage.list_projects(limit=1000)
        if projects:
            ok.append(f"wiki: {len(projects)} initialized project(s)")
        elif settings.get("wiki_enabled"):
            warn.append("wiki: enabled but no initialized projects (run `hippo wiki init`)")
    except Exception as e:  # noqa: BLE001
        warn.append(f"wiki: status failed ({e})")

    try:
        from hippocampus.embeddings import search as semantic_search

        st = semantic_search.stats()
        if st["provider_available"]:
            ok.append(
                f"embeddings: {st['embedded']}/{st['total_fragments']} covered "
                f"(model={st['model']}, dim={st['dim']})"
            )
        else:
            warn.append(
                "embeddings: provider unavailable — install with "
                "`uv pip install -e '.[semantic]'` to enable semantic recall"
            )
    except Exception as e:  # noqa: BLE001
        warn.append(f"embeddings: stats failed ({e})")

    try:
        from hippocampus.clients.hooks import status as hooks_status

        for hs in hooks_status():
            installed = hs["installed"]
            parts = []
            all_present = True
            for ev in installed:
                ok_glyph = OK_MARK if installed[ev] else MISS_MARK
                if not installed[ev]:
                    all_present = False
                parts.append(f"{ev}:{ok_glyph}")
            line = f"hooks/{hs['client']:<11} " + " ".join(parts)
            if all_present:
                ok.append(line)
            else:
                warn.append(line + "  (run `hippo install-hooks`)")
    except Exception as e:  # noqa: BLE001
        warn.append(f"hooks: status failed ({e})")

    try:
        from hippocampus import maintenance

        report = maintenance.audit()
        m = report["metrics"]
        summary = (
            f"audit: {m['fragments_total']} fragments, saturated={m['saturated_ratio']:.0%}, "
            f"noise={m['noise_fragments']}, coverage={m['embedding_coverage']:.0%}, stale_sessions={m['stale_sessions']}"
        )
        if report["ok"]:
            ok.append(summary)
        else:
            warn.append(summary + "  breaches: " + "; ".join(report["breaches"]) + "  (see `hippo audit`)")
    except Exception as e:  # noqa: BLE001
        warn.append(f"audit: failed ({e})")

    try:
        from hippocampus.sync import client as sync_client

        st = sync_client.status()
        if st["enabled"]:
            line = (
                f"sync: device={st['device']} url={st['url']} last_ok={st['last_ok_at'] or 'never'} "
                f"pending={st['pending_ops']}"
            )
            (warn if (st["last_error"] or not st["last_ok_at"]) else ok).append(
                line + (f" last_error={st['last_error']}" if st["last_error"] else "")
            )
        else:
            ok.append("sync: disabled (hippo config set sync_enabled true after setting sync_url/sync_token)")
    except Exception as e:  # noqa: BLE001
        warn.append(f"sync: status failed ({e})")

    for line in ok:
        click.echo(click.style("OK  ", fg="green") + line)
    for line in warn:
        click.echo(click.style("WARN", fg="yellow") + " " + line)

    if warn:
        sys.exit(1)


@click.command("decay")
@click.option("--dry-run/--commit", default=False, help="Preview without mutating")
def decay_cmd(dry_run: bool) -> None:
    """Run one decay cycle."""
    _bootstrap()
    from hippocampus.dynamics import decay as decay_dyn

    result = decay_dyn.run_decay_cycle(dry_run=dry_run)
    click.echo(json.dumps(result.as_dict(), indent=2))


@click.command("archive")
@click.option("--dry-run/--commit", default=False)
def archive_cmd(dry_run: bool) -> None:
    """Run archive sweep."""
    _bootstrap()
    from hippocampus.dynamics import archive as archive_dyn

    result = archive_dyn.run_archive_cycle(dry_run=dry_run)
    click.echo(json.dumps(result.as_dict(), indent=2))


@click.command("health")
@click.option("--duplicates", is_flag=True, help="Include embedding duplicate candidates")
def health_cmd(duplicates: bool) -> None:
    """Operational health snapshot: sessions, mirror, tags, embeddings, duplicates."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.health_snapshot(include_duplicates=duplicates))


@click.command("cleanup-sessions")
@click.option("--dry-run/--commit", default=True, help="Preview without mutating")
def cleanup_sessions_cmd(dry_run: bool) -> None:
    """Clean no-activity sessions and close duplicate active contexts."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.cleanup_sessions(dry_run=dry_run))


@click.command("audit")
def audit_cmd() -> None:
    """Memory-health report (noise, saturation, coverage, stale sessions). Exit 1 on breach."""
    _bootstrap()
    from hippocampus import maintenance

    report = maintenance.audit()
    _echo_json(report)
    if not report["ok"]:
        sys.exit(1)


@click.command("purge-noise")
@click.option("--dry-run/--commit", default=True, help="Preview without mutating")
def purge_noise_cmd(dry_run: bool) -> None:
    """Delete hook-markup fragments and shrink oversized session summaries (backs up first)."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.purge_noise(dry_run=dry_run))


@click.command("maintain")
@click.option("--dry-run/--commit", default=False)
def maintain_cmd(dry_run: bool) -> None:
    """Daily job: archive, clean sessions, prune feedback, reindex embeddings."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.run_daily_maintenance(dry_run=dry_run))


@click.group(name="project")
def project_group() -> None:
    """Project scoping: map repos/paths to a project name (V11)."""


@project_group.command("list")
def project_list_cmd() -> None:
    """Show projects.json rules and fragment counts per project."""
    _bootstrap()
    from hippocampus import projects
    from hippocampus.storage import fragments as F

    _echo_json({
        "path": str(projects.projects_path()),
        "projects": projects.load(),
        "fragments": F.project_counts(),
    })


@project_group.command("add")
@click.argument("name")
@click.option("--remote", multiple=True, help="Remote glob, e.g. gitlab.com/acme/*")
@click.option("--path", "paths", multiple=True, help="Path glob, e.g. ~/work/acme-*")
@click.option("--alias", multiple=True, help="Tag/folder alias used by backfill")
def project_add_cmd(name: str, remote: tuple, paths: tuple, alias: tuple) -> None:
    """Add or extend a project rule."""
    _bootstrap()
    from hippocampus import projects

    click.echo(json.dumps(projects.add(name, remotes=list(remote), paths=list(paths), aliases=list(alias)), indent=2))


@project_group.command("detect")
@click.argument("path", default=".")
def project_detect_cmd(path: str) -> None:
    """Print the project resolved for PATH (default: cwd)."""
    _bootstrap()
    from hippocampus import projects

    resolved = str(Path(path).expanduser().resolve())
    click.echo(json.dumps({"path": resolved, "remote": projects.git_remote(resolved), "project": projects.resolve(resolved)}, indent=2))


@project_group.command("assign")
@click.argument("project")
@click.option("--fragment", "fragment_ids", multiple=True, help="Fragment id (repeatable)")
@click.option("--tag", default=None, help="Assign every fragment carrying this tag")
def project_assign_cmd(project: str, fragment_ids: tuple, tag: Optional[str]) -> None:
    """Assign fragments to PROJECT ('global' clears the project)."""
    _bootstrap()
    from hippocampus import projects
    from hippocampus.storage import fragments as F

    target = None if project == "global" else projects.validate_name(project)
    ids = list(fragment_ids)
    if tag:
        ids += [f.id for f in F.list_by_tag(tag, limit=10_000)]
    for fid in ids:
        F.update_fields(fid, project=target)
    click.echo(json.dumps({"project": target, "updated": len(ids)}, indent=2))


@project_group.command("backfill")
@click.option("--dry-run/--commit", default=True)
def project_backfill_cmd(dry_run: bool) -> None:
    """Assign projects to existing fragments from session paths and tags."""
    _bootstrap()
    from hippocampus import projects

    _echo_json(projects.backfill(dry_run=dry_run))


@click.command("reconcile-mirror")
@click.option("--dry-run/--commit", default=True, help="Preview without mutating")
def reconcile_mirror_cmd(dry_run: bool) -> None:
    """Reconcile the markdown mirror with SQLite canonical fragments."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.reconcile_mirror(dry_run=dry_run))


@click.command("backup")
@click.option("--retention", type=click.IntRange(min=1), default=None)
def backup_cmd(retention: Optional[int]) -> None:
    """Create and verify a consistent SQLite backup."""
    _bootstrap()
    from hippocampus.storage import backup

    click.echo(json.dumps(backup.create(retention=retention), indent=2))


@click.command("restore")
@click.argument("backup_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def restore_cmd(backup_path: Path) -> None:
    """Restore a verified SQLite backup."""
    config.ensure_dirs()
    from hippocampus.storage import backup, db

    result = backup.restore(backup_path)
    db.init_db()
    click.echo(json.dumps(result, indent=2))


@click.group(name="config")
def config_group() -> None:
    """View or change user-mutable settings (working-block mode, idle timer, ...)."""


@config_group.command("show")
def config_show() -> None:
    _bootstrap()
    click.echo(json.dumps(
        {
            "path": str(config.config_path()),
            "settings": config.redacted(config.all_settings()),
        },
        indent=2,
    ))


@config_group.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str) -> None:
    """Persist a setting. `value` is parsed as JSON when possible, else kept as string."""
    _bootstrap()
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = value
    normalised_key = key.replace("-", "_").lower()
    try:
        config.set_setting(normalised_key, parsed)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    click.echo(json.dumps({
        "set": config.redacted({normalised_key: parsed}),
        "all": config.redacted(config.all_settings()),
    }, indent=2))


@click.group(name="confidence")
def confidence_group() -> None:
    """Evidence-model confidence tools."""


@confidence_group.command("report")
@click.option("--since", default=None, help="ISO date/time; only outcomes created at or after it")
def confidence_report(since: str | None) -> None:
    """Counts, top would-be movers and fired correction asks."""
    _bootstrap()
    from hippocampus.dynamics import outcome_report

    _echo_json(outcome_report.build(since))


@confidence_group.command("mark-settled")
def confidence_mark_settled() -> None:
    """Mark all ended, unsettled sessions as settled so history is never replayed."""
    _bootstrap()
    from hippocampus.dynamics import outcomes

    click.echo(json.dumps({"marked": outcomes.mark_ended_settled()}))


@confidence_group.command("rebase")
@click.option("--dry-run", "mode", flag_value="dry-run", help="Print what would change; write nothing")
@click.option("--apply", "mode", flag_value="apply", help="Back up, then rebase confidence and auto-pins")
@click.option("--restore", "mode", flag_value="restore", help="Restore confidence and pins from the backup")
@click.option("--force", is_flag=True, help="Allow --apply when confidence_model is not 'evidence'")
def confidence_rebase(mode: str | None, force: bool) -> None:
    """Reversibly rebase access-model confidence for the evidence model."""
    _bootstrap()
    from hippocampus.dynamics import rebase

    if mode is None:
        raise click.UsageError("choose one of --dry-run, --apply, --restore")
    if mode == "apply" and not force:
        from hippocampus.dynamics import outcomes

        if not outcomes.evidence_mode():
            raise click.ClickException(
                "rebase --apply requires confidence_model=evidence (or pass --force)"
            )
    try:
        result = {"dry-run": rebase.dry_run, "apply": rebase.apply, "restore": rebase.restore}[mode]()
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps({mode: result}, indent=2))


@click.command("reindex")
@click.option("--force/--missing-only", default=False, help="Re-embed everything (default: only missing)")
@click.option("--batch", default=64, show_default=True)
def reindex_cmd(force: bool, batch: int) -> None:
    """Embed fragments for semantic search."""
    _bootstrap()
    from hippocampus.embeddings import search as semantic_search

    result = semantic_search.reindex(force=force, batch=batch)
    click.echo(json.dumps(result, indent=2))


@click.group(name="embeddings")
def embeddings_group() -> None:
    """Embedding status + maintenance."""


@embeddings_group.command("stats")
def embeddings_stats() -> None:
    _bootstrap()
    from hippocampus.embeddings import search as semantic_search

    click.echo(json.dumps(semantic_search.stats(), indent=2))


@embeddings_group.command("bench")
@click.option(
    "--models", "-m",
    default="BAAI/bge-small-en-v1.5,dunzhang/stella_en_1.5B_v5",
    help="Comma-separated list of model names to benchmark.",
)
@click.option(
    "--provider", "-p",
    default="sentence-transformers",
    type=click.Choice(["fastembed", "sentence-transformers"]),
    show_default=True,
)
@click.option(
    "--queries", "-q",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="JSONL file of {query, expected_id} rows. If omitted, uses a self-retrieval test built from every fragment's summary.",
)
def embeddings_bench(models: str, provider: str, queries: Optional[Path]) -> None:
    """Benchmark multiple embedding models on your real fragments.

    Runs hit@1, hit@5, latency for each model. Does NOT touch your
    persistent embeddings — scratch-indexes in memory.
    """
    _bootstrap()
    from hippocampus.embeddings import bench as bench_mod

    model_list = [m.strip() for m in models.split(",") if m.strip()]
    result = bench_mod.bench(
        models=model_list,
        provider=provider,
        queries_path=queries,
    )
    click.echo(json.dumps(result, indent=2))


def register(cli: click.Group) -> None:
    """Register setup, health, maintenance, config, project, and embedding commands."""
    for cmd in (
        init_cmd,
        doctor_cmd,
        decay_cmd,
        archive_cmd,
        health_cmd,
        cleanup_sessions_cmd,
        audit_cmd,
        purge_noise_cmd,
        maintain_cmd,
        project_group,
        reconcile_mirror_cmd,
        backup_cmd,
        restore_cmd,
        config_group,
        confidence_group,
        reindex_cmd,
        embeddings_group,
    ):
        cli.add_command(cmd)
