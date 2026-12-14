"""CLI commands for long-term memory fragments, review, dedup, observe, and tags."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

import click

from hippocampus import config
from hippocampus.cli.common import _bootstrap, _echo_json


@click.command("remember")
@click.option("--content", "-c", help="Fragment content (or pass via stdin)")
@click.option("--summary", "-s", default=None)
@click.option("--tags", "-t", multiple=True, help="Tag (repeatable)")
@click.option("--source-type", default="manual")
@click.option("--source-ref", default=None)
@click.option("--pinned/--no-pinned", default=False)
@click.option("--supersedes", default=None, help="Id of the wrong fragment this one replaces")
@click.option("--project", default=None, help="Store under this project instead of the current one")
@click.option("--global", "global_", is_flag=True, help="Store without a project (visible everywhere)")
def remember_cmd(
    content: Optional[str],
    summary: Optional[str],
    tags: tuple,
    source_type: str,
    source_ref: Optional[str],
    pinned: bool,
    supersedes: Optional[str],
    project: Optional[str],
    global_: bool,
) -> None:
    """Store a synthesized fragment."""
    if project and global_:
        raise click.UsageError("--project and --global are mutually exclusive")
    _bootstrap()
    if content is None:
        content = sys.stdin.read()
    from hippocampus.mcp import tools

    try:
        out = tools.remember(
            content=content,
            summary=summary,
            tags=list(tags),
            source_type=source_type,
            source_ref=source_ref,
            pinned=pinned,
            supersedes=supersedes,
            project=project,
            scope="global" if global_ else "project",
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _echo_json(out)


@click.command("recall")
@click.argument("query")
@click.option("--limit", "-n", default=5, show_default=True)
@click.option("--min-confidence", default=0.0, show_default=True)
@click.option("--context-tag", default=None)
@click.option("--client", "-c", default=None, help="Override HIPPOCAMPUS_CLIENT for this call")
def recall_cmd(
    query: str,
    limit: int,
    min_confidence: float,
    context_tag: Optional[str],
    client: Optional[str],
) -> None:
    """Search + boost."""
    if client:
        os.environ["HIPPOCAMPUS_CLIENT"] = client
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.recall(
        query=query, limit=limit, min_confidence=min_confidence, context_tag=context_tag
    )
    _echo_json(out)


@click.command("forget")
@click.argument("fragment_id")
@click.option("--reason", default=None)
def forget_cmd(fragment_id: str, reason: Optional[str]) -> None:
    """Apply negative feedback to a fragment."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.forget(fragment_id, reason))


@click.command("pin")
@click.argument("fragment_id")
def pin_cmd(fragment_id: str) -> None:
    """Shield a fragment from decay."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.pin(fragment_id))


@click.command("unpin")
@click.argument("fragment_id")
def unpin_cmd(fragment_id: str) -> None:
    """Remove decay shield from a fragment."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.unpin(fragment_id))


@click.command("mark")
@click.argument("fragment_id")
@click.option("--useful/--not-useful", default=True)
@click.option("--reason", default=None)
def mark_cmd(fragment_id: str, useful: bool, reason: Optional[str]) -> None:
    """Explicit feedback on a fragment."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.mark(fragment_id, useful=useful, reason=reason))


@click.command("supersede")
@click.argument("old_id")
@click.argument("new_id")
def supersede_cmd(old_id: str, new_id: str) -> None:
    """Mark OLD_ID as replaced by NEW_ID; OLD_ID stops being recalled or injected."""
    _bootstrap()
    from hippocampus.mcp import tools

    try:
        out = tools.supersede(old_id, new_id)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _echo_json(out)


@click.command("list")
@click.option("--tag", default=None)
@click.option("--min-confidence", default=0.0, show_default=True)
@click.option("--limit", default=20, show_default=True)
def list_cmd(tag: Optional[str], min_confidence: float, limit: int) -> None:
    """List fragments (no boost)."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.list_fragments(tag=tag, min_confidence=min_confidence, limit=limit))


@click.command("stats")
def stats_cmd() -> None:
    """Print memory statistics dashboard."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.get_stats())


@click.command("top")
@click.option("--limit", default=None, type=int, help=f"default: {config.TOP_N_DEFAULT}")
def top_cmd(limit: Optional[int]) -> None:
    """Print top-N fragments by rank."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.top_fragments(limit=limit))


@click.group(name="review")
def review_group() -> None:
    """Review gate: auto-generated fragments stay candidates until approved."""


@review_group.command("list")
@click.option("--limit", default=50, show_default=True)
@click.option("--source-type", multiple=True, help="e.g. session-summary, auto-remembered (repeatable)")
@click.option("--json", "as_json", is_flag=True, help="Print a JSON array with neighbors")
@click.option("--neighbors", default=5, show_default=True, help="With --json: max neighbors per candidate, 0 disables")
@click.option("--threshold", default=0.7, show_default=True, help="With --json: minimum neighbor cosine")
def review_list_cmd(limit: int, source_type: tuple, as_json: bool, neighbors: int, threshold: float) -> None:
    """Candidates awaiting review, newest first."""
    _bootstrap()
    from hippocampus.services import memory as memory_svc
    from hippocampus.storage import fragments as F

    candidates = F.list_candidates(limit=limit, source_type=source_type)
    if not as_json:
        for f in candidates:
            click.echo(f"{f.id}  {f.source_type}  {f.created_at}  {' '.join((f.summary or f.content).split())[:120]}")
        return
    pools: dict[Optional[str], set] = {}
    items = []
    for f in candidates:
        item = {
            "id": f.id,
            "source_type": f.source_type,
            "source_ref": f.source_ref,
            "project": f.project,
            "created_at": f.created_at,
            "summary": f.summary,
            "content": f.content,
            "tags": f.tags,
        }
        if neighbors > 0:
            if f.project not in pools:
                pools[f.project] = F.curated_ids(f.project)
            item["neighbors"] = memory_svc.similar_fragments(
                f, limit=neighbors, threshold=threshold, allowed_ids=pools[f.project], detail=True
            )
        items.append(item)
    _echo_json(items)


@review_group.command("approve")
@click.argument("fragment_ids", nargs=-1, required=True)
def review_approve_cmd(fragment_ids: tuple) -> None:
    """Approve candidates so they can be injected and auto-pinned (does not pin)."""
    _bootstrap()
    from hippocampus.storage import feedback, fragments as F

    approved, missing = [], []
    for fid in fragment_ids:
        if F.update_fields(fid, review_state="approved") is None:
            missing.append(fid)
            continue
        feedback.log(fid, "approve")
        approved.append(fid)
    click.echo(json.dumps({"approved": approved, "missing": missing}, indent=2))


@review_group.command("reject")
@click.argument("fragment_ids", nargs=-1, required=True)
def review_reject_cmd(fragment_ids: tuple) -> None:
    """Archive candidates (mirror file moves to the archive folder); other fragments are skipped."""
    _bootstrap()
    from hippocampus.storage import feedback, fragments as F

    rejected, skipped, missing = [], [], []
    for fid in fragment_ids:
        frag = F.get(fid)
        if frag is None:
            missing.append(fid)
            continue
        if frag.review_state != "candidate":
            skipped.append({"id": fid, "reason": "not a candidate"})
            continue
        feedback.log(fid, "archive", reason="review-reject")
        F.record_rejection(frag)
        F.archive(fid)
        rejected.append(fid)
    click.echo(json.dumps({"rejected": rejected, "skipped": skipped, "missing": missing}, indent=2))


@review_group.command("rejected")
@click.option("--restore", metavar="HASH", default=None, help="Allow a rejected fact again (hash or unique prefix)")
def review_rejected_cmd(restore: Optional[str]) -> None:
    """List facts rejected by review (automatic producers skip them); --restore undoes one."""
    _bootstrap()
    from hippocampus.storage import fragments as F

    if restore:
        click.echo(json.dumps({"restored": F.clear_rejected(restore)}, indent=2))
        return
    _echo_json(F.list_rejected())


@click.command("dream")
@click.option("--limit", type=click.IntRange(min=1), default=20, show_default=True, help="Candidates per batch")
@click.option("--include-radar", is_flag=True, help="Append contradiction & staleness radar findings")
def dream_cmd(limit: int, include_radar: bool) -> None:
    """Print the dreaming agent prompt: HIPPOCAMPUS_DISABLE=1 claude -p "$(hippo dream)"."""
    from hippocampus import dream

    radar_data = None
    if include_radar:
        _bootstrap()
        from hippocampus import maintenance

        radar_data = maintenance.radar()
    click.echo(dream.render(limit, include_radar=include_radar, radar_data=radar_data))


@click.command("radar")
@click.option("--low", type=float, default=0.80, show_default=True, help="Lower cosine bound for contradiction band")
@click.option("--high", type=float, default=0.95, show_default=True, help="Upper cosine bound (exclusive)")
@click.option("--limit", type=int, default=25, show_default=True, help="Max items per section")
def radar_cmd(low: float, high: float, limit: int) -> None:
    """Report potential contradiction pairs and high-hurt stale fragments."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.radar(low=low, high=high, limit=limit))


@click.command("dedup")
@click.option("--threshold", type=float, default=None, help="Cosine similarity above which pairs are duplicates (default 0.95)")
@click.option("--limit", type=int, default=20, help="Max pairs to show")
@click.option("--merge", nargs=2, type=str, default=None, help="Merge fragment A into fragment B (keeper, loser)")
def dedup_cmd(threshold: Optional[float], limit: int, merge: Optional[tuple[str, str]]) -> None:
    """Find near-duplicate fragments by cosine similarity, or merge a specific pair.

    Without --merge, prints candidates as JSON. Use this output to decide which
    pairs to merge with `hippo dedup --merge <keeper> <loser>`.
    """
    _bootstrap()
    from hippocampus.embeddings import dedup as dedup_mod

    if merge:
        keeper, loser = merge
        out = dedup_mod.merge(keeper, loser)
        click.echo(json.dumps(out, indent=2))
        return

    pairs = dedup_mod.find_duplicates(threshold=threshold, limit=limit)
    out = [
        {"keeper": p.keeper, "loser": p.loser, "score": round(p.score, 4)}
        for p in pairs
    ]
    click.echo(json.dumps({"threshold": threshold, "count": len(out), "pairs": out}, indent=2))


@click.command("observe")
@click.option("--source", type=str, default=None, help="JSONL file path (default: ~/.hippocampus/observations.jsonl)")
@click.option("--dry-run", is_flag=True, help="Show what would be created without writing")
def observe_cmd(source: Optional[str], dry_run: bool) -> None:
    """Ingest external observations from a JSONL file into auto-observed fragments.

    Each line must be a JSON object with `content` (required), `summary` (optional),
    `tags` (optional list), `source_ref` (optional). Tracks offset between runs in
    `~/.hippocampus/.observe.offset` so re-running only processes new lines.

    Designed for shell-side / git-side / cron-side automation: append observations
    to the JSONL file from anywhere; this CLI turns them into fragments idempotently.
    """
    _bootstrap()
    from hippocampus.mcp import tools as T

    src = Path(source) if source else (config.HIPPOCAMPUS_HOME / "observations.jsonl")
    offset_path = config.HIPPOCAMPUS_HOME / ".observe.offset"
    if not src.exists():
        click.echo(json.dumps({"status": "no_source", "path": str(src)}, indent=2))
        return

    last_offset = 0
    if offset_path.exists():
        try:
            last_offset = int(offset_path.read_text(encoding="utf-8").strip() or "0")
        except (ValueError, OSError):
            last_offset = 0

    created: list[dict] = []
    with src.open("r", encoding="utf-8") as fh:
        fh.seek(last_offset)
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = (record.get("content") or "").strip()
            if not content:
                continue
            summary = (record.get("summary") or "").strip() or content[:120]
            tags = list(record.get("tags") or []) + ["auto-observed"]
            source_ref = record.get("source_ref")

            if dry_run:
                created.append({"summary": summary, "tags": tags, "source_ref": source_ref})
                continue

            res = T.remember(
                content=content,
                summary=summary,
                tags=tags,
                source_type="auto-observed",
                source_ref=source_ref,
                pinned=False,
            )
            if not res.get("stored"):
                continue
            frag = res["fragment"]
            obs_conf = float(config.get_setting("observe_default_confidence") or 0.30)
            try:
                from hippocampus.storage import fragments as frag_store

                frag_store.update_fields(frag.get("id"), confidence=obs_conf)
            except Exception:
                pass
            created.append({"id": frag.get("id"), "summary": frag.get("summary")})

        new_offset = fh.tell()

    if not dry_run:
        offset_path.write_text(str(new_offset), encoding="utf-8")
        config.secure_file(offset_path)

    click.echo(json.dumps({
        "source": str(src),
        "previous_offset": last_offset,
        "new_offset": new_offset,
        "dry_run": dry_run,
        "created": created,
        "count": len(created),
    }, indent=2))


@click.group(name="tags")
def tags_group() -> None:
    """Tag maintenance."""


@tags_group.command("prune")
@click.option("--apply", is_flag=True, help="Remove the tags (default: dry-run)")
def tags_prune_cmd(apply: bool) -> None:
    """Remove tags that old recalls accreted from context_tag (backs up first)."""
    _bootstrap()
    from hippocampus import maintenance

    _echo_json(maintenance.prune_accreted_tags(dry_run=not apply))


def register(cli: click.Group) -> None:
    """Register memory commands on the root CLI group."""
    for cmd in (
        remember_cmd,
        recall_cmd,
        forget_cmd,
        pin_cmd,
        unpin_cmd,
        mark_cmd,
        supersede_cmd,
        list_cmd,
        stats_cmd,
        top_cmd,
        review_group,
        dream_cmd,
        radar_cmd,
        dedup_cmd,
        observe_cmd,
        tags_group,
    ):
        cli.add_command(cmd)
