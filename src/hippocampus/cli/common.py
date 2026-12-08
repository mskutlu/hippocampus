"""Shared CLI utilities and bootstrap helpers."""

from __future__ import annotations

import json
from typing import Any

import click

from hippocampus import config

OK_MARK = "ok"
MISS_MARK = "x"


def _bootstrap() -> None:
    """Initialise Hippocampus runtime dirs, SQLite schema, and mirror hooks."""
    config.ensure_dirs()
    from hippocampus.storage import db as sdb
    from hippocampus.sync import obsidian_mirror

    sdb.init_db()
    obsidian_mirror.bootstrap_hooks()


def _echo_json(data: Any) -> None:
    """Print `data` as indented UTF-8 JSON to stdout."""
    click.echo(json.dumps(data, indent=2, ensure_ascii=False))
