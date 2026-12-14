"""CLI commands for the database-backed LLM Wiki."""

from __future__ import annotations

import sys
from typing import Optional

import click

from hippocampus.cli.common import _bootstrap, _echo_json


@click.group("wiki")
def wiki_group() -> None:
    """Database-backed LLM Wiki workflows."""


@wiki_group.command("init")
@click.option("--project", "-p", default=None, help="Project key; defaults to current workspace")
@click.option("--title", default=None, help="Human-readable wiki title")
@click.option("--workspace-path", default=None, help="Workspace path to associate with the project")
@click.option("--export-root", default=None, help="Where markdown files should be materialized")
@click.option("--materialize", is_flag=True, help="Also create/export markdown files")
def wiki_init_cmd(
    project: Optional[str],
    title: Optional[str],
    workspace_path: Optional[str],
    export_root: Optional[str],
    materialize: bool,
) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.wiki_init(
        project=project,
        title=title,
        workspace_path=workspace_path,
        export_root=export_root,
        materialize=materialize,
    )
    _echo_json(out)


@wiki_group.command("status")
@click.option("--project", "-p", default=None)
def wiki_status_cmd(project: Optional[str]) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.wiki_status(project=project))


@wiki_group.command("lint")
@click.option("--project", "-p", default=None)
def wiki_lint_cmd(project: Optional[str]) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.wiki_lint(project=project))


@wiki_group.command("export")
@click.option("--project", "-p", default=None)
def wiki_export_cmd(project: Optional[str]) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.wiki_export(project=project))


@wiki_group.command("ingest")
@click.argument("raw_path")
@click.option("--project", "-p", default=None)
@click.option("--dry-run", is_flag=True)
@click.option("--materialize", is_flag=True)
def wiki_ingest_cmd(raw_path: str, project: Optional[str], dry_run: bool, materialize: bool) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.wiki_ingest(raw_path=raw_path, project=project, dry_run=dry_run, materialize=materialize)
    _echo_json(out)


@wiki_group.command("query")
@click.argument("question")
@click.option("--project", "-p", default=None)
@click.option("--limit", default=None, type=int)
def wiki_query_cmd(question: str, project: Optional[str], limit: Optional[int]) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.wiki_query(question=question, project=project, limit=limit))


@wiki_group.command("file-answer")
@click.argument("title")
@click.option("--project", "-p", default=None)
@click.option("--stdin", "read_stdin", is_flag=True, help="Read answer markdown from stdin")
@click.option("--content", "-c", default=None, help="Answer markdown")
@click.option("--materialize", is_flag=True)
@click.option("--source-id", "source_ids", multiple=True)
def wiki_file_answer_cmd(
    title: str,
    project: Optional[str],
    read_stdin: bool,
    content: Optional[str],
    materialize: bool,
    source_ids: tuple[str, ...],
) -> None:
    _bootstrap()
    if read_stdin or content is None:
        content = sys.stdin.read()
    from hippocampus.mcp import tools

    out = tools.wiki_file_answer(
        title=title,
        markdown=content or "",
        project=project,
        materialize=materialize,
        source_ids=source_ids,
    )
    _echo_json(out)


@wiki_group.command("index")
@click.option("--project", "-p", default=None)
@click.option("--render", "render_only", is_flag=True, help="Print rendered markdown only")
def wiki_index_cmd(project: Optional[str], render_only: bool) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.wiki_index(project=project)
    if render_only and out.get("ok"):
        click.echo(out.get("markdown", ""))
        return
    _echo_json(out)


@wiki_group.command("log")
@click.option("--project", "-p", default=None)
@click.option("--tail", default=20, show_default=True)
@click.option("--render", "render_only", is_flag=True, help="Print rendered markdown only")
def wiki_log_cmd(project: Optional[str], tail: int, render_only: bool) -> None:
    _bootstrap()
    from hippocampus.mcp import tools

    out = tools.wiki_log(project=project, limit=tail)
    if render_only and out.get("ok"):
        click.echo(out.get("markdown", ""))
        return
    _echo_json(out)


@wiki_group.command("get")
@click.argument("page")
@click.option("--project", "-p", default=None)
def wiki_get_cmd(page: str, project: Optional[str]) -> None:
    """Get a wiki page by ID, path, or title."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.wiki_get_page(page=page, project=project))


@wiki_group.command("update")
@click.argument("page")
@click.option("--content", "-c", default=None, help="Updated page markdown")
@click.option("--stdin", "read_stdin", is_flag=True, help="Read updated markdown from stdin")
@click.option("--title", default=None, help="Updated page title")
@click.option("--status", default=None, help="Updated page status")
@click.option("--project", "-p", default=None)
@click.option("--materialize", is_flag=True)
def wiki_update_cmd(
    page: str,
    content: Optional[str],
    read_stdin: bool,
    title: Optional[str],
    status: Optional[str],
    project: Optional[str],
    materialize: bool,
) -> None:
    """Update an existing wiki page's markdown, title, or status."""
    _bootstrap()
    if read_stdin or content is None:
        content = sys.stdin.read()
    from hippocampus.mcp import tools

    out = tools.wiki_update_page(
        page=page,
        markdown=content or "",
        title=title,
        status=status,
        project=project,
        materialize=materialize,
    )
    _echo_json(out)


@wiki_group.command("delete")
@click.argument("page")
@click.option("--project", "-p", default=None)
def wiki_delete_cmd(page: str, project: Optional[str]) -> None:
    """Delete a wiki page by ID, path, or title."""
    _bootstrap()
    from hippocampus.mcp import tools

    _echo_json(tools.wiki_delete_page(page=page, project=project))


@wiki_group.command("sync-fragments")
@click.option("--project", "-p", default=None)
@click.option(
    "--direction",
    type=click.Choice(["wiki-to-fragments", "fragments-to-wiki"]),
    default="wiki-to-fragments",
    show_default=True,
)
@click.option("--dry-run", is_flag=True)
def wiki_sync_fragments_cmd(project: Optional[str], direction: str, dry_run: bool) -> None:
    """Sync curated wiki pages with approved memory fragments."""
    _bootstrap()
    from hippocampus.wiki import bridge

    _echo_json(bridge.sync_fragments(project=project, direction=direction, dry_run=dry_run))


def register(cli: click.Group) -> None:
    """Register wiki commands on the root CLI group."""
    cli.add_command(wiki_group)
