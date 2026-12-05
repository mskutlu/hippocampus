"""Client registry.

Each registered client is a tuple of (name, default_path, header-if-creating,
mcp-server-config-path-hint). The paths are defaults; users can override via
CLI flags or env vars when something is installed in an unusual place.

The registry is deliberately simple so we can add new clients (Cursor,
continue.dev, Zed, ...) by appending one line.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from hippocampus import config  # noqa: F401  (re-exported by adapters)


@dataclass(frozen=True)
class ClientSpec:
    name: str                       # stable id ('devin', 'claude-code', ...)
    label: str                      # human-friendly name
    rules_path: Path                # file receiving the injection block
    creation_header: str            # header used when creating a fresh rules file
    mcp_config_path: Path | None    # where to register the MCP server (optional)
    mcp_config_format: str          # 'devin-json' | 'claude-json' | 'windsurf-mcp' | 'antigravity-mcp' | 'opencode-json' | 'vscode-mcp-json' | 'cursor-mcp-json' | 'codex-toml' | 'pi-extension' | 'zcode-json' | 'zed-json' | 'hermes-yaml'
    rules_working_block: bool = True  # False: shared file, hooks carry it

    @property
    def exists(self) -> bool:
        return self.rules_path.exists()


HOME = Path.home()


def _vscode_user_dir() -> Path:
    if sys.platform == "darwin":
        return HOME / "Library" / "Application Support" / "Code" / "User"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "Code" / "User"
        return HOME / "AppData" / "Roaming" / "Code" / "User"
    return HOME / ".config" / "Code" / "User"


def _zed_config_dir() -> Path:
    """Zed keeps user config in the same place on macOS and Linux (no
    Application Support convention like VS Code) and under %APPDATA% on
    Windows. See docs/src/configuring-zed.md in zed-industries/zed.
    """
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "Zed"
        return HOME / "AppData" / "Roaming" / "Zed"
    return HOME / ".config" / "zed"


_VSCODE_COPILOT_HEADER = """---
name: Hippocampus Memory
description: Always-on long-term and working memory injected by Hippocampus for VS Code Copilot.
applyTo: "**"
---

# Hippocampus Memory for VS Code Copilot

This file is managed by Hippocampus. The marker blocks below are regenerated automatically.
"""

# Cursor reads `.mdc` rule files with YAML frontmatter. `alwaysApply: true`
# makes the rule part of every chat session (globs / description are ignored
# in that mode). This is the reliable always-on injection mechanism for
# Cursor — its `beforeSubmitPrompt` hook cannot inject context, so the rules
# file (plus the `sessionStart` hook) is what surfaces memory each turn.
_CURSOR_HEADER = """---
alwaysApply: true
description: Always-on long-term and working memory injected by Hippocampus for Cursor.
---

# Hippocampus Memory for Cursor

This file is managed by Hippocampus. The marker blocks below are regenerated automatically.
"""

# Antigravity (CLI `agy`, App, and IDE) loads modular global rules from
# ~/.gemini/config/rules/*.md. Every file in rules/ must declare YAML
# frontmatter with a valid `trigger` (`always_on` keeps it active across all
# conversations without colliding with user-owned ~/.gemini/GEMINI.md).
_ANTIGRAVITY_HEADER = """---
trigger: always_on
description: Always-on long-term and working memory injected by Hippocampus for Antigravity.
---

# Hippocampus Memory for Antigravity

This file is managed by Hippocampus. The marker blocks below are regenerated automatically.
"""

CLIENTS: list[ClientSpec] = [
    ClientSpec(
        name="devin",
        label="Devin CLI",
        rules_path=HOME / ".config" / "devin" / "AGENTS.md",
        creation_header="# Devin Global Rules",
        mcp_config_path=HOME / ".config" / "devin" / "config.json",
        mcp_config_format="devin-json",
    ),
    ClientSpec(
        name="claude-code",
        label="Claude Code",
        rules_path=HOME / ".claude" / "CLAUDE.md",
        creation_header="# Claude Code Global Rules",
        mcp_config_path=HOME / ".claude.json",
        mcp_config_format="claude-json",
        rules_working_block=False,
    ),
    ClientSpec(
        name="opencode",
        label="OpenCode",
        rules_path=HOME / ".config" / "opencode" / "AGENTS.md",
        creation_header="# OpenCode Global Rules",
        mcp_config_path=HOME / ".config" / "opencode" / "opencode.json",
        mcp_config_format="opencode-json",
    ),
    ClientSpec(
        name="windsurf",
        label="Windsurf",
        rules_path=HOME / ".codeium" / "windsurf" / "memories" / "global_rules.md",
        creation_header="# Windsurf Global Rules",
        mcp_config_path=HOME / ".codeium" / "windsurf" / "mcp_config.json",
        mcp_config_format="windsurf-mcp",
    ),
    ClientSpec(
        name="antigravity",
        label="Antigravity",
        rules_path=HOME / ".gemini" / "config" / "rules" / "hippocampus.md",
        creation_header=_ANTIGRAVITY_HEADER,
        mcp_config_path=HOME / ".gemini" / "config" / "mcp_config.json",
        mcp_config_format="antigravity-mcp",
    ),
    ClientSpec(
        name="vscode-copilot",
        label="VS Code Copilot",
        rules_path=HOME / ".copilot" / "instructions" / "hippocampus.instructions.md",
        creation_header=_VSCODE_COPILOT_HEADER,
        mcp_config_path=_vscode_user_dir() / "mcp.json",
        mcp_config_format="vscode-mcp-json",
    ),
    ClientSpec(
        name="cursor",
        label="Cursor",
        rules_path=HOME / ".cursor" / "rules" / "hippocampus.mdc",
        creation_header=_CURSOR_HEADER,
        mcp_config_path=HOME / ".cursor" / "mcp.json",
        mcp_config_format="cursor-mcp-json",
    ),
    ClientSpec(
        name="codex",
        label="Codex",
        rules_path=HOME / ".codex" / "AGENTS.md",
        creation_header="# Codex Global Instructions",
        mcp_config_path=HOME / ".codex" / "config.toml",
        mcp_config_format="codex-toml",
    ),
    # Pi (@earendil-works/pi-coding-agent) deliberately ships without native MCP
    # support — capabilities are added via TypeScript extensions auto-discovered
    # under ~/.pi/agent/extensions/. We "register" by installing the bundled
    # `hippocampus` extension dir (spawns the Hippocampus MCP server and re-exposes
    # all 15 tools through pi.registerTool() + auto-trigger session_start /
    # user_message hooks).
    ClientSpec(
        name="pi",
        label="Pi Agent",
        rules_path=HOME / ".pi" / "agent" / "AGENTS.md",
        creation_header="# Pi Agent Global Rules",
        mcp_config_path=HOME / ".pi" / "agent" / "extensions" / "hippocampus",
        mcp_config_format="pi-extension",
    ),
    # ZCode (z.ai desktop harness for GLM). Reads ~/.zcode/AGENTS.md as its
    # user-global instructions on every task start. User-scope MCP servers
    # live in ~/.zcode/cli/config.json under {"mcp": {"servers": {...}}}.
    ClientSpec(
        name="zcode",
        label="ZCode",
        rules_path=HOME / ".zcode" / "AGENTS.md",
        creation_header="# ZCode Global Instructions",
        mcp_config_path=HOME / ".zcode" / "cli" / "config.json",
        mcp_config_format="zcode-json",
    ),
    # Zed reads a global AGENTS.md as always-on instructions (since Zed
    # 1.4's Skills/Instructions rework) and registers MCP servers under a
    # top-level `context_servers` key in settings.json — not `mcpServers`.
    # Zed has no shell lifecycle hook system, so (like Codex/OpenCode/
    # Windsurf/ZCode) it relies on the rules file plus direct MCP tool calls.
    ClientSpec(
        name="zed",
        label="Zed",
        rules_path=_zed_config_dir() / "AGENTS.md",
        creation_header="# Zed Global Instructions",
        mcp_config_path=_zed_config_dir() / "settings.json",
        mcp_config_format="zed-json",
    ),
    # Hermes Agent reads MCP servers from ~/.hermes/config.yaml under
    # `mcp_servers`. Its SOUL.md is loaded into every session as the global
    # identity/context file, so it is the appropriate always-on injection
    # target for the Hippocampus protocol and working-memory blocks.
    ClientSpec(
        name="hermes",
        label="Hermes Agent",
        rules_path=HOME / ".hermes" / "SOUL.md",
        creation_header="# Hermes Agent Persona",
        mcp_config_path=HOME / ".hermes" / "config.yaml",
        mcp_config_format="hermes-yaml",
    ),
]


def by_name(name: str) -> ClientSpec | None:
    for spec in CLIENTS:
        if spec.name == name:
            return spec
    return None
