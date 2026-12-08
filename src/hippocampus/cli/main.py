"""`hippo` CLI entry point.

Subcommands are organized across focused modules under `hippocampus.cli` and
registered onto `cli` here.
"""

from __future__ import annotations

import os  # noqa: F401  (re-exported for tests monkeypatching main.os)

import click

from hippocampus import config  # noqa: F401
from hippocampus.cli import (
    a2a_cmds,
    client_cmds,
    maintenance_cmds,
    memory_cmds,
    sync_cmds,
    wiki_cmds,
    working_cmds,
)
from hippocampus.cli.common import MISS_MARK, OK_MARK, _bootstrap, _echo_json  # noqa: F401


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="hippocampus")
def cli() -> None:
    """Hippocampus — shared long-term memory for AI assistants."""


for _mod in (
    maintenance_cmds,
    working_cmds,
    memory_cmds,
    sync_cmds,
    client_cmds,
    wiki_cmds,
    a2a_cmds,
):
    _mod.register(cli)


if __name__ == "__main__":
    cli()
