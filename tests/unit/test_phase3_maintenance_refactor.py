"""Phase 3A tests — utils, domain services, MCP/CLI splits, handoff pruning, and maintenance/doctor_fix."""

from __future__ import annotations

import ast
import json
import os
import re
import time
from pathlib import Path

from click.testing import CliRunner


def test_utc_now_format():
    from hippocampus import utils

    ts = utils.utc_now()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", ts)


def test_domain_modules_do_not_import_mcp_tools():
    src_root = Path(__file__).resolve().parents[2] / "src" / "hippocampus"
    targets = [
        src_root / "dynamics" / "decay.py",
        src_root / "dynamics" / "autoremember.py",
        src_root / "embeddings" / "dedup.py",
        src_root / "maintenance.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("hippocampus.mcp"), (
                        f"{path} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("hippocampus.mcp"), f"{path} imports from {mod}"
                if mod == "hippocampus":
                    for alias in node.names:
                        assert alias.name != "mcp", f"{path} imports mcp from hippocampus"


def test_services_layer_and_mcp_tools_facade(hippo_env):
    from hippocampus.mcp import tools
    from hippocampus.services import memory as memory_svc, working as working_svc
    from hippocampus.storage import ledger as ledger_store, sessions

    assert tools._check_supersedable is memory_svc.check_supersedable
    assert tools._link_supersede is memory_svc.link_supersede
    assert tools._derive_summary is memory_svc.derive_summary
    assert tools._render_ledger_as_fragment is memory_svc.render_ledger_as_fragment
    assert tools._is_markup is memory_svc.is_markup
    assert tools._similar_fragments is memory_svc.similar_fragments
    assert tools._refresh_working_block is working_svc.refresh_working_block
    assert tools._write_session_handoff is working_svc.write_session_handoff
    assert tools._settle_outcomes is working_svc.settle_outcomes
    assert tools._session_row is working_svc.session_row
    assert tools.auto_end_idle_sessions is working_svc.auto_end_idle_sessions

    sid = sessions.open_session("pytest")
    ledger_store.log_entry(sid, "pytest", "goal", "Verify services facade")
    entries = ledger_store.current_entries(sid)
    assert memory_svc.derive_summary(entries) == "Session summary: Verify services facade"
    rendered = memory_svc.render_ledger_as_fragment(entries, explicit_summary=None)
    assert "**Goal**" in rendered


def test_handoff_prune_orphans(hippo_env):
    from hippocampus import handoff
    from hippocampus.storage import sessions

    hdir = handoff.handoff_dir()
    hdir.mkdir(parents=True, exist_ok=True)

    active_sid = sessions.open_session("pytest")
    active_file = hdir / f"{active_sid}.md"
    active_file.write_text("# active", encoding="utf-8")

    recent_orphan = hdir / "sess_recent_orphan.md"
    recent_orphan.write_text("# recent orphan", encoding="utf-8")

    old_orphan = hdir / "sess_old_orphan.md"
    old_orphan.write_text("# old orphan", encoding="utf-8")

    old_time = time.time() - (45 * 86400)
    os.utime(active_file, (old_time, old_time))
    os.utime(old_orphan, (old_time, old_time))

    preview = handoff.prune_orphans(retention_days=30, dry_run=True)
    assert preview["dry_run"] is True
    assert preview["pruned"] == 1
    assert preview["files"] == [str(old_orphan)]
    assert old_orphan.exists()

    committed = handoff.prune_orphans(retention_days=30, dry_run=False)
    assert committed["dry_run"] is False
    assert committed["pruned"] == 1
    assert committed["files"] == [str(old_orphan)]
    assert not old_orphan.exists()
    assert active_file.exists()
    assert recent_orphan.exists()


def test_run_daily_maintenance_enhanced(hippo_env):
    from hippocampus import config, handoff, maintenance
    from hippocampus.storage import fragments as frag_store, sessions, transcript as transcript_store
    from hippocampus.storage.db import get_conn

    # 1. Old transcript row beyond transcript_retention_days (30)
    sid = sessions.open_session("pytest")
    transcript_store.log_entry(
        session_id=sid,
        client="pytest",
        session_key="k1",
        role="user",
        content="stale transcript",
    )
    with get_conn() as conn:
        conn.execute(
            "UPDATE session_transcript SET created_at = '2020-01-01T00:00:00.000000Z'"
        )

    # 2. Old orphan handoff file
    hdir = handoff.handoff_dir()
    hdir.mkdir(parents=True, exist_ok=True)
    orphan_handoff = hdir / "sess_gone.md"
    orphan_handoff.write_text("stale handoff", encoding="utf-8")
    old_time = time.time() - (45 * 86400)
    os.utime(orphan_handoff, (old_time, old_time))

    # 3. Orphan mirror markdown file
    config.ensure_dirs()
    orphan_mirror = config.FRAGMENTS_DIR / "frag_ORPHAN000000000000000000.md"
    orphan_mirror.write_text("orphan mirror", encoding="utf-8")
    kept = frag_store.create("keep me", summary="keep")
    kept_mirror = config.FRAGMENTS_DIR / f"{kept.id}.md"
    kept_mirror.unlink()  # also test missing mirror recreation

    dry = maintenance.run_daily_maintenance(dry_run=True)
    assert dry["backup"] == {"skipped": True}
    assert dry["transcripts_pruned"] == 0
    assert dry["handoffs"]["pruned"] == 1
    assert dry["mirror"]["orphan_files"] == 1
    assert dry["mirror"]["missing_files"] == 1
    assert orphan_handoff.exists()
    assert orphan_mirror.exists()

    out = maintenance.run_daily_maintenance(dry_run=False)
    assert {"dry_run", "backup", "archive", "sessions", "feedback_pruned", "transcripts_pruned", "handoffs", "mirror", "vacuum_reclaimed_bytes", "reindex"} <= set(out)
    assert Path(out["backup"]["path"]).exists()
    assert out["transcripts_pruned"] == 1
    assert out["handoffs"]["pruned"] == 1
    assert not orphan_handoff.exists()
    assert out["mirror"]["removed_orphan_files"] == 1
    assert out["mirror"]["written_missing_files"] == 1
    assert not orphan_mirror.exists()
    assert kept_mirror.exists()


def test_doctor_fix_and_cli_invocation(hippo_env):
    from hippocampus import config, maintenance
    from hippocampus.cli.main import cli
    from hippocampus.clients import registry
    from hippocampus.storage import fragments as frag_store

    frag = frag_store.create("Doctor fix test fact", summary="Doctor fix", project="proj-a")
    # Global fragment for injection block
    frag_store.create("Global doctor fix fact", summary="Global fact", project=None)
    orphan_mirror = config.FRAGMENTS_DIR / "frag_DEAD00000000000000000000.md"
    orphan_mirror.write_text("stale", encoding="utf-8")
    kept_mirror = config.FRAGMENTS_DIR / f"{frag.id}.md"
    kept_mirror.unlink()

    res = maintenance.doctor_fix()
    assert res["ok"] is True
    assert res["mirror"]["removed_orphan_files"] == 1
    assert res["mirror"]["written_missing_files"] == 1
    assert not orphan_mirror.exists()
    assert kept_mirror.exists()
    assert "reindex" in res
    assert res["inject"]["commit"] is True
    assert config.INJECTION_FILE.exists()
    antigravity_rules = registry.by_name("antigravity").rules_path
    assert config.INJECTION_MARKER_START in antigravity_rules.read_text(encoding="utf-8")

    # Also invoke via CLI `hippo doctor --fix`
    cli_res = CliRunner().invoke(cli, ["doctor", "--fix"])
    assert cli_res.exit_code == 0, cli_res.output
    payload = json.loads(cli_res.output)
    assert payload["ok"] is True
    assert "mirror" in payload and "reindex" in payload and "inject" in payload


def test_split_cli_help_and_subcommands(hippo_env, monkeypatch):
    import sys
    import types
    from hippocampus.cli.main import cli

    runner = CliRunner()
    help_res = runner.invoke(cli, ["--help"])
    assert help_res.exit_code == 0, help_res.output

    expected_commands = [
        "init",
        "doctor",
        "remember",
        "recall",
        "forget",
        "pin",
        "unpin",
        "mark",
        "supersede",
        "list",
        "stats",
        "top",
        "review",
        "dream",
        "dedup",
        "observe",
        "tags",
        "session",
        "progress",
        "handoff",
        "transcript",
        "context",
        "autoremember",
        "wiki",
        "a2a",
        "sync",
        "register",
        "unregister",
        "inject",
        "strip-blocks",
        "install-hooks",
        "uninstall-hooks",
        "hooks-status",
        "hook",
        "web",
        "decay",
        "archive",
        "health",
        "cleanup-sessions",
        "audit",
        "purge-noise",
        "maintain",
        "project",
        "reconcile-mirror",
        "backup",
        "restore",
        "config",
        "confidence",
        "reindex",
        "embeddings",
    ]
    for name in expected_commands:
        assert name in cli.commands, f"missing CLI command {name!r}"

    for cmd in ("doctor", "remember", "progress", "wiki", "a2a", "sync", "hook"):
        r = runner.invoke(cli, [cmd, "--help"])
        assert r.exit_code == 0, f"{cmd} --help failed: {r.output}"

    # Verify `hippo hook` delegates to hippocampus.clients.hook_runner.run
    fake_runner = types.ModuleType("hippocampus.clients.hook_runner")
    calls = []

    def _run(event: str, *, client: str) -> str:
        calls.append((event, client))
        return json.dumps({"event": event, "client": client})

    fake_runner.run = _run
    monkeypatch.setitem(sys.modules, "hippocampus.clients.hook_runner", fake_runner)
    hook_res = runner.invoke(cli, ["hook", "SessionStart", "--client", "antigravity"])
    assert hook_res.exit_code == 0, hook_res.output
    assert calls == [("SessionStart", "antigravity")]
    assert json.loads(hook_res.output) == {"event": "SessionStart", "client": "antigravity"}
