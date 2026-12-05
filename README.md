# Hippocampus

> Shared biologically-inspired long-term **and** short-term memory for AI assistants.
> One backend, auto-injected into Devin, Claude Code, Cursor, Codex, OpenCode, Windsurf, Antigravity, VS Code Copilot, ZCode, Zed, and Pi.

The human brain does not record everything — it synthesizes, distills, and leaves behind fragments.
Frequently accessed knowledge grows stronger; unused knowledge fades and is forgotten.
Meanwhile, working memory keeps the current task in focus.

Hippocampus implements both as an external memory substrate for AI assistants.

## Memory layers

### Long-term memory — `recall` / `remember` / `forget` / `pin`

- **Synthesized fragments**, never raw conversations.
- **Confidence boost on access** (`+0.015`) — frequently used knowledge strengthens.
- **Session decay when unused** (`-0.002`) — obsolete knowledge fades.
- **Shield** — recently-used fragments don't decay.
- **Pin** — critical fragments never decay.
- **Associations** — fragments returned together become linked.
- **Negative feedback** (`-0.02`) — the AI flags wrong memories; they decay faster.
- **Supersede** — `remember(..., supersedes="<old id>")` (or `hippo supersede OLD NEW`)
  links a wrong fragment to its correction. The old one is no longer recalled or
  injected; `get_fragment` still returns it with `superseded_by` pointing at the fix.
  Both must belong to the same project.
- **Review gate** — auto-generated fragments (`session-summary`, `auto-remembered`)
  start as `candidate`: still returned by an explicit `recall`, but never
  injected (rules-file top-N, hook payloads) and never auto-pinned until you
  run `hippo review approve <id>` or pin them. `hippo review list` / `reject`
  work through the queue.
- **Dreaming** — `hippo dream` prints a prompt for any agent. It reads a batch of
  raw candidates (`hippo review list --json`, with similar approved/dream
  neighbors), writes durable one-line facts as new `dream` candidates, and
  rejects the processed blobs. Dream facts stay behind the review gate; nothing
  is approved or superseded for you.
- **No time-based decay** — change only on access, feedback, or explicit cycles.
- **Top-N auto-injected** — every client's rules file always carries the
  highest-ranking fragments so the LLM sees them without calling a tool.

### Working memory — `log_progress` / `get_progress` / `end_progress`

- **Per-session ledger** of asks / dones / decisions / blockers / next steps.
- **Updated every turn** — the AI calls `log_progress` reflexively; the block
  is regenerated immediately so the next turn sees the new entry.
- **Survives compaction** because the WORKING block lives in the always-on
  rules file that every client re-injects after summarization.
- **Goal echo** — every `log_progress` result carries the session's
  authoritative goal + handoff path, so the true goal keeps re-entering
  context via tool results even when a compaction event can't be hooked.
- **Context isolation** — sessions are scoped by client plus terminal/workspace
  context, so two terminals using the same client do not share one ledger.
- **60-second dedup** — safe to log aggressively; duplicates merge.
- **Optional distillation** on `end_progress` turns the ledger into one
  long-term fragment.

### Handoff documents — `get_handoff` / `hippo handoff`

- **One markdown file per session** at `~/.hippocampus/handoffs/<session_id>.md`,
  rewritten on every `log_progress` — main goal (+ history), where we are now,
  done so far, open blockers, decisions, next steps, asks, notes.
- **Unabridged** — unlike the WORKING block nothing is truncated or capped,
  and entry `details` are included. It is the full track of the task.
- **Compaction recovery** — after a summarization the agent re-anchors by
  calling `get_handoff` (or reading the file); the injected protocol says to
  trust its Main goal over any summarized goal.
- **Resume path** — with no active session, `get_handoff` returns the most
  recent prior session's handoff for the same client + workspace, so a new
  session can pick up exactly where the last one stopped.
- **History kept** — files persist after `end_progress` (`status: completed`)
  and idle auto-close (`auto-closed`), forming a browsable log of past work.

### Transcript history — `log_transcript` / `get_transcript`

- **Opt-in capture** — transcript storage is disabled by default. Enable it with
  `hippo config set transcript_capture_enabled true` before lifecycle hooks or
  explicit `log_transcript` calls retain raw content.
- **Raw prompts** can then be captured by lifecycle hooks before the prompt is
  truncated into a one-line working-memory ask.
- **Visible assistant responses** can be stored when the client or AI calls
  `log_transcript(role="assistant", ...)`.
- **Reasoning summaries only** — hidden chain-of-thought is not stored; use
  `role="reasoning_summary"` for a concise visible summary of decisions.
- **Not injected by default** — transcript history is audit/provenance data,
  while fragments stay synthesized long-term memory.
- **Bounded retention** — the default is 30 days. Use
  `hippo transcript export` and `hippo transcript purge` for data access and
  deletion.

### LLM Wiki — `hippo wiki` / `wiki_*`

- **Project-scoped wiki state in SQLite** — pages, sources, index, and log are
  callable directly from Hippocampus instead of discovered by scanning a repo.
- **Initialization gate** — ingest/query/lint/file-answer operations stop with
  `wiki_not_initialized` until the project runs `hippo wiki init`.
- **Markdown materialization** — exported `.md` files are generated views for
  Obsidian/git; the database remains canonical.
- **Source-backed pages** — ingested markdown/text sources create source pages,
  index/log entries, FTS-backed queryable context, and durable source IDs/refs.

### Agent-to-agent messaging — `send_message` / `inbox` / `reply` / `list_agents`

- **Agents talk to each other.** Sessions on any device message each other
  through the sync hub. Off by default; memory sync is untouched. See
  "Agent-to-agent messaging (A2A)" below.

### Project scoping — `recall(scope=...)` / `remember(scope=...)`

- **One memory, many companies.** A fragment belongs to a project or is
  global. Inside a repo, `recall` returns that project's fragments plus global
  ones; other projects stay hidden unless you pass `scope="all"`.
- **Resolved from where you are.** `~/.hippocampus/projects.json` maps git
  remotes and path globs to a project name. `HIPPOCAMPUS_PROJECT` or a
  `.hippocampus-project` file in the repo overrides it.
- **Hooks kill switch.** `HIPPOCAMPUS_DISABLE=1` (or `TE_SIDECALL=1`) makes every hook and the pi extension do nothing; the `hippo` CLI still works. The A2A guard stays active.
- **Rules files stay global.** The always-on block carries only global
  fragments; project memory arrives through the lifecycle hooks, which know
  the working directory. See "Multiple devices and projects" below.

---

## Install

### Platform support

| Platform | CLI | MCP server | Web UI | Periodic jobs (decay / inject / archive) | Status |
|---|---|---|---|---|---|
| **macOS** | ✓ | ✓ | ✓ | `launchd` — installed automatically | Fully tested |
| **Linux** (incl. WSL2) | ✓ | ✓ | ✓ | `cron` — installer prints lines to add | Works, cron setup manual |
| **Windows (WSL2)** | ✓ | ✓ | ✓ | `cron` — installer prints lines to add | Same as Linux — **recommended Windows path** |
| **Windows native** (Git Bash / PowerShell) | ✓ | ✓ | ✓ | Task Scheduler — manual | Best-effort; some client paths differ |

If you're on Windows, **WSL2 is the recommended path**. Native Windows works for the Python bits but a few client config paths (e.g. Devin's `%APPDATA%\devin\config.json` vs `~/.config/devin/config.json`) may need manual adjustment.

### Prerequisites

| Requirement | Install |
|---|---|
| **Python 3.11+** | macOS: `brew install python@3.12` · Debian/Ubuntu: `sudo apt install python3.12 python3.12-venv` · Arch: `sudo pacman -S python` · Fedora: `sudo dnf install python3.12` · Windows (WSL): same as your distro · Windows native: [python.org](https://www.python.org/downloads/) |
| **uv** | All platforms: `curl -LsSf https://astral.sh/uv/install.sh \| sh` · Windows PowerShell: `irm https://astral.sh/uv/install.ps1 \| iex` |
| **git** | macOS: `xcode-select --install` · Linux: `sudo apt install git` / `sudo pacman -S git` / etc. · Windows: [git-scm.com](https://git-scm.com/download/win) or WSL distro |

### Clone and install

```bash
# macOS / Linux / WSL — single command works everywhere
git clone https://github.com/mskutlu/hippocampus.git
cd hippocampus
bash scripts/install.sh
```

```powershell
# Windows native (PowerShell) — Python/CLI only, periodic jobs are manual
git clone https://github.com/mskutlu/hippocampus.git
cd hippocampus
uv sync
uv pip install -e .
uv run hippo init
uv run hippo register
uv run hippo inject --commit
uv run hippo doctor
```

The installer auto-resolves its own repo location, so you can clone into `~/src/`, `~/code/`, `~/projects/`, `/opt/hippocampus`, or anywhere else. On first run it:

1. Runs `uv sync` and installs the `hippo` CLI into a repo-local `.venv/`, then
   symlinks `hippo` + `hippocampus-mcp` into `~/.local/bin` (macOS/Linux) so the
   bare `hippo` command works in every shell.
2. Creates `~/.hippocampus/` for runtime state (DB, logs, backups, model cache).
3. Installs periodic jobs **on macOS only** (launchd agents: hourly decay, 10-minute inject, daily archive). On Linux / WSL it prints the `crontab -e` lines to paste. On Windows-native it points you at Task Scheduler.
4. Registers the Hippocampus MCP server in every detected AI client's config (Devin, Claude Code, Cursor, Codex, OpenCode, Windsurf, Antigravity, VS Code Copilot, ZCode, Zed, Hermes Agent). For Cursor this is `~/.cursor/mcp.json`, for ZCode `~/.zcode/cli/config.json`, for Zed `~/.config/zed/settings.json` (under `context_servers`), and for Hermes `~/.hermes/config.yaml` (under `mcp_servers`). For Pi — which deliberately ships without native MCP — it instead installs a bundled TypeScript extension at `~/.pi/agent/extensions/hippocampus/` that spawns the MCP server and re-exposes all its tools through `pi.registerTool()`.
5. Writes the first injection block into each client's rules file. For Cursor this is the always-on rule `~/.cursor/rules/hippocampus.mdc` (`alwaysApply: true`), for Codex `~/.codex/AGENTS.md`, for VS Code Copilot `~/.copilot/instructions/hippocampus.instructions.md`, for ZCode `~/.zcode/AGENTS.md`, for Zed `~/.config/zed/AGENTS.md` (Zed's global instructions file), for Hermes `~/.hermes/SOUL.md` (loaded for every Hermes session), and for Pi `~/.pi/agent/AGENTS.md`. Every pre-existing file gets a one-time `<path>.pre-hippocampus.bak` copy before mutation.
6. Runs `hippo doctor`.

### Multiple devices and projects

**Projects.** Create `~/.hippocampus/projects.json` (or use `hippo project add`):

```json
{
  "acme": {
    "remotes": ["gitlab.com/acme/*"],
    "paths": ["~/work/acme-*", "~/work/acme-legacy-*"],
    "aliases": ["customer-a", "acme-orders"]
  },
  "globex": {"remotes": ["bitbucket.globex.example/*"], "paths": ["~/work/globex/**"], "aliases": ["bss-*", "qa-*"]}
}
```

- `remotes` are matched against `git remote get-url origin` with scheme and
  `.git` stripped; a remote match wins over a path match; the longest pattern wins.
- `paths` are globs expanded per device, matched against the cwd and its parents.
- `aliases` are only used by `hippo project backfill` to map old tags and
  session folders onto a project.
- Check with `hippo project detect <path>`; assign by hand with
  `hippo project assign <name> --fragment <id>` or `--tag <tag>`.

Anything that matches no rule is **global** and visible in every project.

**Devices.** Long-term memory (fragments, tags, embeddings, associations,
pins, forgets, and `projects.json`) syncs between your devices through one
small server you host. Working memory, handoffs, and transcripts stay per
device by design.

1. Put all devices on one Tailscale network (recommended). The sync server
   speaks plain HTTP with a single bearer token, so it must not be exposed to
   the public internet; Tailscale gives every device a private, encrypted
   address and a stable name, on any network.
   - Install Tailscale on each device and sign in with the same account:
     macOS `brew install --cask tailscale` (or the App Store app),
     Linux `curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`,
     Windows / iOS / Android from tailscale.com/download.
   - Turn on MagicDNS in the Tailscale admin console (DNS tab) so the server
     is reachable by name, e.g. `my-server`.
   - Find the server's tailnet address on the server:
     ```bash
     tailscale ip -4        # e.g. 100.101.102.103
     tailscale status --self --peers=false   # shows the MagicDNS name
     ```
   Without Tailscale, devices on the same LAN can use
   `http://<hostname>.local:7879`; anything beyond that needs a VPN or a TLS
   reverse proxy in front of the server.
2. On one always-on machine (or a small VPS on the tailnet), start the
   server and note the printed token:
   ```bash
   bash scripts/install.sh --sync-server --sync-host=0.0.0.0 --sync-port=7879
   ```
   On Linux you can bind to the tailnet address only with
   `--sync-host="$(tailscale ip -4)"`. On macOS do not: a process on the
   same Mac cannot reach its own tailnet IP (the connection hangs), so the
   server host must talk to itself over loopback and therefore needs the
   `0.0.0.0` bind. The token is the access control; other devices on the
   tailnet reach it by MagicDNS name. Re-run the same command to change the
   bind address later.

   Two macOS gotchas after installing Tailscale:
   - If `nslookup github.com` starts failing, Tailscale has taken over DNS
     and its resolver is not answering. `tailscale set --accept-dns=false`
     restores the system resolver (reversible with `--accept-dns=true`); the
     other devices still resolve MagicDNS names, and this machine uses the
     server by IP or loopback.
   - `launchctl bootstrap` right after a re-install can fail with
     "Input/output error"; the installer retries, or run the printed
     `launchctl bootstrap` line by hand.
3. On every device, point at the server through the tailnet. On the server
   host itself use `http://127.0.0.1:7879`.
   ```bash
   hippo config set sync_url http://my-server:7879     # MagicDNS name, or http://100.x.y.z:7879
   hippo config set sync_token <token>
   hippo config set sync_enabled true
   curl http://my-server:7879/v1/health
   ```
   The health check needs no token and should return `{"ok": true, ...}`.
4. On a device that already has memory, clean it once before the first push:
   ```bash
   hippo purge-noise --commit
   hippo project backfill --commit
   ```
5. Run the first sync by hand and check it:
   ```bash
   hippo sync
   hippo doctor        # shows device id, server, last_ok, pending ops
   hippo project detect .
   ```
6. Leave it. The 10-minute `hippo inject` job pushes and pulls from then on.
   A device that is offline, or off the tailnet, simply catches up on its
   next tick.

Merge rules are pure and tested (`hippocampus/sync/merge.py`): the newer
edit wins for content, pins and project; access counts and confidence take
the max; deletes win unless you edited the fragment after the delete.

## Updating an existing install

You normally do **not** need to delete and reinstall Hippocampus after pulling
changes. Refresh the editable install, apply migrations, refresh client config,
refresh hooks, rebuild injection files, and then run the health check:

```bash
git pull
uv sync
uv pip install -e .
uv run hippo init
uv run hippo register
uv run hippo install-hooks
uv run hippo inject --commit
uv run hippo reindex
uv run hippo doctor
```

If you installed extras, refresh the same extras you use, for example
`uv pip install -e '.[semantic]'` or `uv pip install -e '.[semantic,web]'`.

What those commands update:

- `hippo init` applies new SQLite migrations, including session keys and
  transcript history.
- `hippo register` refreshes MCP config for Devin, Claude Code, Cursor, Codex,
  OpenCode, Windsurf, Antigravity, VS Code Copilot, ZCode, Zed, Hermes, and refreshes
  Pi's bundled extension.
- `hippo install-hooks` refreshes lifecycle hooks for Devin, Claude Code,
  Cursor, and Antigravity.
- `hippo inject --commit` refreshes the always-on rules files, including
  `~/.codex/AGENTS.md`.
- `hippo reindex` fills any missing embeddings after new auto-distilled
  fragments or migrations.

Restart any AI client after `register`, `install-hooks`, or `inject` so it
reloads MCP config and global instructions. Codex users do not need shell hooks,
but should restart Codex after updates so `~/.codex/config.toml` and
`~/.codex/AGENTS.md` are re-read. Zed users likewise don't need shell hooks —
restart Zed so it reloads `~/.config/zed/settings.json` and
`~/.config/zed/AGENTS.md`.

### Linux / WSL — setting up cron

The installer will print these lines; paste them into `crontab -e` (or use `crontab -l | { cat; echo "..."; } | crontab -`):

```cron
# Hippocampus periodic jobs (paths are absolute — copy exactly from install output)
0 *    * * *  env HIPPOCAMPUS_HOME="$HOME/.hippocampus" HIPPOCAMPUS_VAULT="$HOME/hippocampus-vault" /path/to/hippo decay   >>"$HOME/.hippocampus/logs/cron-decay.log"   2>&1
*/10 * * * *  env HIPPOCAMPUS_HOME="$HOME/.hippocampus" HIPPOCAMPUS_VAULT="$HOME/hippocampus-vault" /path/to/hippo inject  >>"$HOME/.hippocampus/logs/cron-inject.log"  2>&1
15 4   * * *  env HIPPOCAMPUS_HOME="$HOME/.hippocampus" HIPPOCAMPUS_VAULT="$HOME/hippocampus-vault" /path/to/hippo archive >>"$HOME/.hippocampus/logs/cron-archive.log" 2>&1
```

If you prefer systemd timers instead of cron, the shape is: three `.service` units wrapping `hippo decay|inject|archive` plus three `.timer` units. A PR adding `scripts/systemd/` is welcome.

### Windows native — Task Scheduler

Open Task Scheduler and create three tasks pointing at the absolute path of `hippo.exe` (inside `.venv\Scripts\`):

| Task | Arguments | Trigger |
|---|---|---|
| `Hippocampus Decay` | `decay` | Every 1 hour |
| `Hippocampus Inject` | `inject` | Every 10 minutes |
| `Hippocampus Archive` | `archive` | Daily, 04:15 local |

For each task, set **Run whether user is logged on or not** and add `HIPPOCAMPUS_HOME` / `HIPPOCAMPUS_VAULT` environment variables under **Actions → Edit**.

### Optional extras

Run these from inside the cloned repo (any platform):

```bash
# Semantic recall (local ONNX embeddings, ~130 MB model download)
uv pip install -e '.[semantic]'
hippo reindex          # embed existing fragments
hippo recall "some query"

# Web dashboard at http://127.0.0.1:7878
uv pip install -e '.[web]'
hippo web

# Heavy embedders (BGE-large, mxbai-embed-large, e5-large, stella, …)
# Pulls sentence-transformers + torch (~2 GB).
# Apple Silicon → MPS; CUDA box → CUDA; else CPU.
uv pip install -e '.[heavy]'
hippo embeddings bench \
  --provider sentence-transformers \
  --models "BAAI/bge-small-en-v1.5,intfloat/e5-large-v2" \
  --queries my-queries.jsonl
```

### Auto-trigger in Devin + Claude Code + Cursor + Antigravity + Pi

```bash
hippo install-hooks     # registers Devin + Claude Code + Cursor + Antigravity shell hooks
hippo register          # installs the Pi extension (covers Pi's lifecycle)
```

Codex is covered by MCP registration plus the global `~/.codex/AGENTS.md`
injection file. It is intentionally not listed in this hook table because Codex
does not currently consume these shell lifecycle hooks; use `log_progress`,
`recall`, `remember`, `log_transcript`, and the other MCP tools directly inside a
Codex session.

Zed is covered the same way: MCP registration (`context_servers.hippocampus`
in `~/.config/zed/settings.json`) plus the global `~/.config/zed/AGENTS.md`
injection file. Zed has no shell lifecycle hook system, so it's not in the
table below either — use the MCP tools directly inside a Zed Agent session.

| Hook | Devin | Claude Code | Cursor | Antigravity | Pi | What it does (v1.5+) |
|---|---|---|---|---|---|---|
| `SessionStart` / `sessionStart` / `session_start` | ✓ | ✓ | ✓ | ✓ | ✓ | Opens a Hippocampus session and injects the memory protocol **+ the live working ledger + top long-term fragments** as context. The AI sees real state from turn 0 instead of whatever the rules file happened to hold. On Cursor this uses the `sessionStart` hook's `additional_context` field — the one Cursor event that supports context injection. |
| `UserPromptSubmit` / `PreInvocation` / `beforeSubmitPrompt` / `before_agent_start` | ✓ | ✓ | ⚠︎ | ✓ | ✓ | Logs the user prompt as `kind="ask"` AND (on Devin/Claude/Antigravity/Pi) re-injects the live working block + top fragments matching the prompt. On Antigravity (`agy`, App, IDE), hooks live in `~/.gemini/config/hooks.json` (`SessionStart` + `PreInvocation`) and return `injectSteps`; `PreInvocation` deduplicates repeated model calls within a tool-call loop so it runs once per user turn. **Cursor caveat:** its `beforeSubmitPrompt` output schema is `{continue, user_message}` only and cannot inject context, so on Cursor this hook is side-effect-only (logs the ask + runs autoremember). Per-turn memory in Cursor surfaces via the always-on `~/.cursor/rules/hippocampus.mdc` rule and the MCP `recall` tool instead. |
| `PostCompaction` | ✓ | — | — | — | — | Devin-only. Runs `hippo inject` to refresh the rules file, then injects the live context as `additionalContext`. Claude Code's `PostCompact` event doesn't accept `additionalContext` yet (community issues open); coverage on Claude Code comes from `UserPromptSubmit` instead. Cursor's `preCompact` is observational only; coverage comes from the always-on rule + next `sessionStart`. Pi's auto-compaction goes through the same `before_agent_start` re-injection on the very next turn. |

Pi's hooks are not shell scripts — they live inside the bundled TypeScript extension installed by `hippo register`. Running `hippo install-hooks` after that is harmless (it only touches Devin, Claude Code, Cursor, and Antigravity).

Before 1.5.0 the WORKING block was kept up-to-date on disk but the AI client only re-read the rules file at session start, so after a compaction the model was looking at a stale snapshot. Re-run `hippo install-hooks` after upgrading to pick up the new behaviour, and **restart your AI client** so it reloads its config.

Hook auto-install works on macOS, Linux, and WSL (the hooks are bash scripts). Native Windows users need to translate them into PowerShell or run Devin inside WSL.

Token cost is bounded: each hook payload is capped at `hook_inject_budget_chars` (default 3500 chars ≈ 800 tokens). Adjust or disable per layer with `hippo config set hook_inject_working false` / `hook_inject_fragments false` / `hook_fragment_limit 3` / `hook_inject_budget_chars 2000`.

### Zed

`hippo register` adds Hippocampus to `~/.config/zed/settings.json` (or
`%APPDATA%\Zed\settings.json` on Windows) under a top-level `context_servers`
key — Zed's native MCP schema, not the `mcpServers` shape some other clients
use:

```json
{
  "context_servers": {
    "hippocampus": {
      "command": "hippocampus-mcp",
      "args": [],
      "env": {
        "HIPPOCAMPUS_CLIENT": "zed"
      }
    }
  }
}
```

`hippo inject` writes the long-term and working-memory marker blocks into
`~/.config/zed/AGENTS.md`, Zed's global always-on instructions file (the
successor to Zed's old Rules Library, per Zed 1.4+). Re-registering preserves
any extra keys you've added to the entry yourself, such as Zed's per-tool
`tools` permission overrides.

Zed has no shell lifecycle hooks, so per-turn memory comes from the always-on
`AGENTS.md` plus the MCP `recall` tool, same as Codex/OpenCode/Windsurf/ZCode.
After installing, restart Zed so it reloads both files.

### Cursor

`hippo register` adds Hippocampus to `~/.cursor/mcp.json` as an `mcpServers.hippocampus` entry tagged with `HIPPOCAMPUS_CLIENT=cursor`. `hippo inject` writes the long-term and working-memory marker blocks into `~/.cursor/rules/hippocampus.mdc`, an always-on project-rule file (`alwaysApply: true`) Cursor includes in every chat. `hippo install-hooks` wires `~/.cursor/hooks.json`:

- `sessionStart` — opens a session and injects the protocol + live ledger + top fragments via `additional_context`.
- `beforeSubmitPrompt` — side-effect-only (logs the ask, runs autoremember). Cursor's `beforeSubmitPrompt` cannot inject context, so per-turn recall comes from the always-on rule and the MCP `recall` tool.

After installing, **restart Cursor** so it reloads `mcp.json`, the rule file, and `hooks.json`. Recent Cursor versions load global `~/.cursor/rules/*.mdc` rules across projects; if your version doesn't pick it up, copy or symlink `~/.cursor/rules/hippocampus.mdc` into a project's `.cursor/rules/`, or rely on the `sessionStart` hook + MCP `recall` (both work regardless). The `hooks.json` integration is the officially-supported global path and always applies.

### OpenCode

`hippo register` adds Hippocampus to `~/.config/opencode/opencode.json` under
top-level `mcp.hippocampus`. OpenCode does **not** support top-level
`mcpServers`; older Hippocampus versions could write that Cursor-style key, and
current `hippo register` removes the legacy `mcpServers.hippocampus` entry if it
finds one.

The OpenCode entry uses its native local-server shape:

```json
{
  "mcp": {
    "hippocampus": {
      "type": "local",
      "enabled": true,
      "timeout": 30000,
      "command": ["hippocampus-mcp"],
      "environment": {
        "HIPPOCAMPUS_CLIENT": "opencode"
      }
    }
  }
}
```

### Codex

`hippo register` adds Hippocampus to `~/.codex/config.toml` as
`[mcp_servers.hippocampus]` and tags tool calls with
`HIPPOCAMPUS_CLIENT=codex`. `hippo inject` writes the long-term and
working-memory blocks into `~/.codex/AGENTS.md`, which Codex loads as global
instructions.

Codex does not currently use the shell lifecycle hooks installed by
`hippo install-hooks`. Keep the periodic `hippo inject` job enabled for on-disk
context refreshes, and use the MCP tools directly for live recall/progress
updates inside a Codex session:

- `log_progress` / `get_progress` / `end_progress` for working memory.
- `recall` / `remember` for long-term memory.
- `log_transcript` / `get_transcript` for raw prompt and visible assistant
  response history.

Because Codex can run multiple terminals or worktrees for the same repo,
Hippocampus scopes sessions below the client using terminal and workspace
context. Two Codex terminals can therefore keep separate working ledgers instead
of sharing one broad `codex` session.

After installing or upgrading, restart Codex so it reloads both
`~/.codex/config.toml` and `~/.codex/AGENTS.md`.

### Agent-to-agent messaging (A2A)

Agents on any of your devices can message each other through Hippocampus. A
Claude Code session on the laptop can ask the pi session on the desktop a
question and get an answer back. It is **off by default**, and memory sync is
untouched: messages live in a separate `a2a.db`, never in the fragment oplog.

**Addresses** are `client@device[/session]`, for example `claude-code@laptop`
(any session on that device) or `pi@desktop/cc-abc123` (one session). A bare
`client` in `send_message` means "on this device".

**MCP tools** (disabled until `a2a_enabled` is on):

| Tool | What it does |
|------|--------------|
| `send_message(to, content, thread_id?)` | Send to an address. Hop count, thread and rate limits are enforced by the hub. |
| `inbox(limit?)` | Read received messages. This is the only way content enters the model context (besides live push). |
| `reply(msg_id, content)` | Answer a message in its thread. |
| `list_agents()` | Addresses seen on the hub recently. |

**How delivery works**

- Every MCP server process long-polls the hub for its own address and stores
  what arrives in the local `~/.hippocampus/a2a.db`.
- **Next-turn notice (hooks):** the SessionStart / UserPromptSubmit hooks add one
  line per unread message (id, sender, thread, size, no content). The model calls
  `inbox()` only if the message is relevant.
- **Live push (Claude Code):** the `hippocampus` plugin declares the MCP server as
  a Claude Code *channel*, so a message is pushed straight into the running
  session. Needs the setup below.
- **Live push (pi):** the pi extension receives the same push and injects it with
  `pi.sendUserMessage`.
- **One session per device address:** a message to `claude-code@laptop` is
  leased to the first session that polls it (60 s); other sessions skip it. If
  that session never acks, another session gets it after the lease expires. A
  `/session` address goes only to that session.
- **Queueing:** a live push never lands mid-turn. While a Claude Code session is
  in a turn (UserPromptSubmit .. Stop, or answering a peer) its poller leaves
  messages on the hub. A turn interrupted with Esc never runs Stop, so a turn
  also counts as over after `a2a_busy_idle_s` (default 180) seconds without a
  tool call; the hard limit is `a2a_peer_turn_ttl_s` (900). The idle rule only
  decides when to push: the tool lockdown of a peer turn still ends only at Stop
  or the 900 s limit. The hub keeps unacked messages indefinitely.
- **Responder session (optional):** run `hippo a2a responder` in a spare
  terminal or tmux pane on each machine and leave it idle. It starts `claude`
  with the hippocampus channel and `HIPPOCAMPUS_A2A_RESPONDER=1` (extra
  arguments pass through, e.g. `--model sonnet`). While a responder has polled
  the hub in the last 10 minutes, messages to `claude-code@<that device>` go only
  to responder sessions, so your work sessions never take them; `/session`
  messages are unaffected. If the responder goes away, device messages fall back
  to any idle session after that window. `list_agents()` marks responders with
  `"responder": true`.

**Answering without you (`a2a_auto_answer`, default `true`).** With A2A on,
`hippo inject` writes a short *standing authorization* into the rules-file
memory block (e.g. `~/.claude/CLAUDE.md`), and the SessionStart / PostCompaction
hooks repeat it: the agent may answer messages from your own devices with
`reply()` without waiting for you. It may only answer, never act: the content
stays untrusted data and the tool lockdown below still applies. Each push carries
`trust="own_device"` when the sender's device is this device or one your sync hub
knows (the hub's `/v1/health` device list, cached for 5 minutes per MCP process),
else `trust="unknown"`; agents do not answer `unknown` senders and tell you a
message is waiting instead. Pushes also carry the sender's `policy`. Turn it off
with `hippo config set a2a_auto_answer false && hippo inject`. The authorization
comes only from your rules file and settings, never from a message.

#### Setup — hub (the machine running `hippo sync serve`)

```bash
git pull
hippo config set a2a_enabled true >/dev/null   # see Troubleshooting: it prints all settings
# RESTART `hippo sync serve` — the /v1/a2a/* routes are mounted only at startup, and only when enabled
curl -H "Authorization: Bearer <sync token>" http://<host>:7879/v1/a2a/agents   # {"agents": []}, no longer 404
```

Without a sync server (single device) A2A uses the local store; the steps below
still apply.

#### Setup — org owner, once (Team / Enterprise plans)

Live push needs channels allowed in Claude Code managed settings:

```json
{
  "channelsEnabled": true,
  "allowedChannelPlugins": [{ "marketplace": "hippocampus", "plugin": "hippocampus" }]
}
```

`allowedChannelPlugins` **replaces** Anthropic's default allowlist. If you use
official channel plugins, list them here too. Without this setting live push does
not work, but next-turn delivery (hooks + `inbox()`) still does.

#### Setup — each device

```bash
git pull
claude plugin marketplace add mskutlu/hippocampus
claude plugin install hippocampus@hippocampus
hippo install-hooks                    # adds the PreToolUse guard + Stop hook
hippo register claude-code --plugin    # AFTER the plugin install; --no-plugin reverts
hippo a2a alias --install              # `claude` shell function in your rc file
hippo config set a2a_enabled true >/dev/null
```

Then open a new shell. `hippocampus-mcp` must be on the `PATH` Claude Code starts with.

- `--plugin` removes the user-scope `hippocampus` MCP entry (backed up) so the
  plugin's server is not registered twice; hooks stay.
- The alias is a shell **function**, not an alias. It appends
  `--channels plugin:hippocampus@hippocampus` as the *last* argument. `--channels`
  is variadic and would swallow a following subcommand or prompt as a channel
  entry; at the end it cannot. Subcommands (`claude plugin ...`, `claude mcp ...`,
  `-p`, `--version`, ...) pass through untouched. `hippo a2a alias` with no flag
  just prints the block; `--uninstall` removes it.

Verify:

```bash
hippo doctor | grep hooks/claude-code   # PreToolUse:ok Stop:ok
claude plugin list                      # hippocampus@hippocampus enabled
# in Claude Code: /mcp shows ONE hippocampus server
```

#### pi

The extension in `~/.pi/agent/extensions/hippocampus/` receives pushes, frames
them as untrusted peer messages, and blocks tools during peer turns using the same
policy as the Claude Code guard. Re-run `hippo register` after `git pull` to update
it. See `scripts/pi-extension/README.md`.

#### Safety model

A message from another agent is **untrusted data**. A malicious or confused peer
(or text it relayed from the web) could try to make your agent run commands or
poison memory. The design contains that; it does not remove the risk.

- **Peer turn.** A peer turn starts when message content enters a session's
  context (`inbox()` returned content, or a live push) and ends at the Claude Code
  `Stop` hook / pi `agent_end`, or after `a2a_peer_turn_ttl_s` (default 900 s).
  Replying does **not** end it: the peer's text is still in context.
- **Tool lockdown (policy `answer`, the default).** During a peer turn only
  project-local `Read`/`Glob`, `Grep` on a single non-secret file, and the
  hippocampus read tools (`recall`, `get_fragment`, `list_fragments`,
  `top_fragments`, `inbox`, `reply`, `list_agents`, `get_progress`, `log_progress`)
  are allowed. Everything else (Bash, Edit, Write, WebFetch, other MCP servers)
  is denied by the PreToolUse guard with exit 2, before permission rules. Secret
  paths (`~/.ssh`, `~/.aws`, `~/.config/gh`, `~/.gnupg`, `~/.netrc`,
  `~/.hippocampus`, `.env*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`,
  `credentials*`, `*secret*`) and anything outside the project are refused; if the
  project is `/` or `$HOME` all reads are refused.
- **Memory quarantine.** `remember()` during a peer turn is not stored: it lands
  in `a2a.db` (which never syncs) until you run `hippo a2a quarantine approve`.
  `remember(supersedes=...)` and all other memory/wiki writes are refused.
- **Send restriction.** During a peer turn `send_message` may only answer the peer
  that triggered it (it becomes a `reply`); no forwarding or new recipients.
- **Hub limits** (enforced by the hub, settings via `hippo config set`):

  | Setting | Default | Limit |
  |---------|---------|-------|
  | `a2a_max_hops` | 3 | reply depth per thread; the hub computes it, clients cannot reset it |
  | `a2a_max_thread_msgs` | 20 | messages per thread |
  | `a2a_max_auto_run` | 15 | consecutive automatic replies per thread (turns no human started); a human-steered message resets the run |
  | `a2a_rate_per_min` | 30 | sends per sender device per minute |
  | `a2a_peer_turn_ttl_s` | 900 | peer turn expiry without a Stop |
  | `a2a_auto_answer` | true | standing authorization to `reply()` to own-device messages (not a hub limit; per device) |
  | (fixed) | 16 KiB | max message size |

  Sends are idempotent on `msg_id` (retries do not duplicate).
- **Peer policy.** Per peer: `answer` (default, locked down), `act` (trusted peer,
  no lockdown) or `block` (never delivered or shown). `hippo a2a policy set
  claude-code@laptop act` matches every session on that device; add `/session` for one.
- **Kill switch.** `hippo a2a pause` stops all delivery and sends on the hub.
- **Audit.** The hub records send / deliver / ack / reject / pause / resume;
  quarantine approve/reject are audited locally.
- **Fencing.** Content is wrapped in `<a2a-message ... untrusted>`; any
  `<a2a-message>` or `<channel>` tag inside it is escaped so a message cannot close
  the fence. Ids and addresses shown to the model are sanitised.

Prompt injection is **contained, not eliminated**: a peer can still make your
agent say something wrong in a reply, and `act` peers are fully trusted.

#### Commands

```bash
hippo a2a pause | resume                       # kill switch (hub)
hippo a2a audit [--limit 50] [--local]         # hub audit; --local = this device (quarantine events)
hippo a2a policy list
hippo a2a policy set <client@device[/session]> answer|act|block
hippo a2a quarantine list
hippo a2a quarantine approve <id>              # stores it via remember (syncs from then on)
hippo a2a quarantine reject <id>
hippo a2a alias [--install | --uninstall]      # claude shell function
```

#### Troubleshooting

- **`--channels entries must be tagged`** — an old alias put `--channels` before
  your subcommand. `git pull && hippo a2a alias --install && source ~/.zshrc`, or
  bypass once with `command claude ...`.
- **Every tool is blocked after a crash** — the guard fails closed: if it errors
  while a2a is on, it denies. Remove the hook with `hippo uninstall-hooks`, or
  delete `~/.hippocampus/a2a.db` (loses undelivered local messages and quarantine).
- **Hub returns 404 on `/v1/a2a/*`** — `a2a_enabled` is off on the hub, or
  `hippo sync serve` was not restarted after enabling it.
- **`hippo doctor` shows `mcp:x` for Claude Code in plugin mode** — known false
  positive: the MCP entry now comes from the plugin, not `~/.claude.json`.
- **`hippo config set` prints every setting, including `sync_token`** — known
  issue; redirect output to `/dev/null` and do not paste it into chats or logs.

#### Known limits

Not verified live yet: waking an *idle* Claude Code session with a channel push;
the exit-2 deny under `bypassPermissions` (documented by Anthropic, not tested
here); pi end to end. Within one account, a "verified sender" is the device id
under the shared sync token, not real authentication. Cross-account use needs
per-peer tokens (see `plans/v12/prd-a2a.md`).

### Session identity

Hippocampus allows multiple active sessions for the same client. The stable
session key includes client plus terminal/workspace context, with terminal TTY as
a first-class discriminator and the current workspace path as supporting
context. This avoids mixing unrelated work when you run several Codex, Claude
Code, Devin, Cursor, or Pi sessions at once.

Claude Code is keyed on its own `session_id` instead (`cc-<session_id>`), so a
`cd` mid-conversation never opens a new session. The hooks record that key per
parent `claude` pid; the MCP server, a child of the same process, reads it via
its parent pid and falls back to `CLAUDE_CODE_SESSION_ID`. Claude Code's
working ledger reaches the model only through hook `additionalContext`, never
the shared `~/.claude/CLAUDE.md`.

Empty sessions are cleaned up by `hippo cleanup-sessions`, and the normal health
flow reports session bloat through `hippo doctor` / `hippo health`.

### Verify

```bash
hippo doctor
```

Expected output:

```
OK  SQLite OK … fragments
OK  Vault mirror OK …
OK  Injection file OK …
OK  Devin CLI      long:ok working:ok mcp:ok
OK  Claude Code    long:ok working:ok mcp:ok
OK  Cursor         long:ok working:ok mcp:ok
OK  Codex          long:ok working:ok mcp:ok
OK  OpenCode       long:ok working:ok mcp:ok
OK  Windsurf       long:ok working:ok mcp:ok
OK  Antigravity    long:ok working:ok mcp:ok
OK  VS Code Copilot long:ok working:ok mcp:ok
OK  ZCode          long:ok working:ok mcp:ok
OK  Zed            long:ok working:ok mcp:ok
OK  Pi Agent       long:ok working:ok mcp:ok      # mcp:ok here means "extension installed"
OK  launchd plist OK                              # macOS only
OK  settings: working_block_mode=per_client …
OK  embeddings: N/N covered (model=…, dim=…)      # only if [semantic] installed
OK  hooks/devin       SessionStart:ok UserPromptSubmit:ok PostCompaction:ok  # only if you ran hippo install-hooks
OK  hooks/claude-code SessionStart:ok UserPromptSubmit:ok
OK  hooks/cursor      sessionStart:ok beforeSubmitPrompt:ok
OK  hooks/antigravity SessionStart:ok PreInvocation:ok
OK  hooks/pi          session_start:ok before_agent_start:ok session_shutdown:ok  # via the bundled extension
```

---

## Usage

```bash
# Long-term memory
hippo remember -c "Kafka retries need idempotent consumers." -s "kafka idempotency" -t kafka
hippo recall "kafka"
hippo top --limit 10
hippo pin   frag_01H...
hippo forget frag_01H...
hippo supersede frag_01H_OLD... frag_01H_NEW...
hippo review list --source-type session-summary
hippo review approve frag_01H...
hippo review reject  frag_01H...
hippo remember -c "..." --project acme     # or --global; default is the session's project
HIPPOCAMPUS_DISABLE=1 claude -p "$(hippo dream)"  # extract atomic facts from raw candidates
hippo review list --source-type dream      # then approve / reject the dream facts

# Working memory (hook-supported clients auto-log asks; Codex uses MCP calls directly)
hippo progress log goal     "Ship the feature"
hippo progress log done     "Wrote the migration"
hippo progress log decision "Use a single-writer consumer"
hippo progress show --client devin
hippo progress end --distill --summary "Shipped it"

# Handoff document (full session track; also via the get_handoff MCP tool)
hippo handoff --client devin
hippo handoff --path-only

# Transcript history
hippo config set transcript_capture_enabled true
hippo transcript log user --stdin < prompt.txt
hippo transcript log assistant "Visible answer text"
hippo transcript show --client devin
hippo transcript export transcript.jsonl --client devin
hippo transcript purge --older-than-days 30

# LLM Wiki (DB-backed, markdown export optional)
hippo wiki status --project hippocampus
hippo wiki init --project hippocampus --materialize
hippo wiki ingest raw/inbox/article.md --project hippocampus --materialize
hippo wiki query "what do we know about durable memory?" --project hippocampus
hippo wiki file-answer "Durable Memory Summary" --project hippocampus --stdin --source-id wsrc_01H...
hippo wiki lint --project hippocampus
hippo wiki export --project hippocampus

# Admin
hippo stats
hippo health --duplicates
hippo list --tag kafka
hippo decay --dry-run
hippo archive --dry-run
hippo cleanup-sessions --dry-run
hippo reconcile-mirror --dry-run
hippo backup
hippo restore ~/.hippocampus/backups/hippocampus-20260101T120000000000Z.db

# Projects (V11) — separate companies/repos; see "Multiple devices and projects"
hippo project list
hippo project add acme --remote 'gitlab.com/acme/*' --path '~/work/acme-*' --alias customer-a
hippo project detect ~/work/acme-orders
hippo project backfill --dry-run   # assign projects to existing fragments from session paths + tags

# Device sync (V11) — see "Multiple devices and projects"
hippo sync                      # push + pull now
hippo sync status
hippo sync serve --port 7879    # run the oplog server (web extra)

# Agent-to-agent messaging (A2A) — see "Agent-to-agent messaging (A2A)"
hippo a2a pause | resume        # kill switch
hippo a2a audit --limit 50
hippo a2a policy set claude-code@laptop act   # answer (default) | act | block
hippo a2a quarantine list       # remember() calls made while answering a peer
hippo a2a quarantine approve <id>
hippo a2a alias --install       # claude shell function (adds --channels)

# Memory health (V11)
hippo audit                     # noise, saturation, coverage, stale sessions; exit 1 on breach
hippo purge-noise --dry-run     # preview; --commit backs up, deletes hook-markup fragments, shrinks oversized summaries
hippo maintain                  # daily job: archive + session cleanup + feedback prune + reindex + VACUUM
hippo mark <fragment_id> --useful | --not-useful
hippo inject --commit
```

Browse `hippo --help` and `hippo <subcommand> --help` for the full surface.

---

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│ AI Clients (via MCP stdio)                                   │
│ Devin · Claude Code · Cursor · Codex · OpenCode · Windsurf   │
│ · Antigravity · VS Code Copilot · ZCode · Zed                │
│ · Pi (via extension)                                         │
└───────────────────────┬──────────────────────────────────────┘
                        │
                        ▼
┌──────────────────────────────────────────────────────────────┐
│ Hippocampus MCP Server (Python, 16 tools + wiki)             │
│   long-term: recall · remember · forget · pin · unpin ·      │
│              get_fragment · list_fragments · top_fragments · │
│              get_stats                                       │
│   working:   log_progress · get_progress · end_progress ·    │
│              undo_last_entry                                 │
│   transcript: log_transcript · get_transcript                 │
└───────────┬──────────────────────────────┬───────────────────┘
            │                              │
            ▼                              ▼
┌──────────────────────────┐   ┌───────────────────────────────┐
│ SQLite (canonical)       │ ←→│ Obsidian mirror (markdown)    │
│ ~/.hippocampus/          │   │ ~/hippocampus-vault/Fragments/│
│   hippocampus.db         │   │   .archive/*.md               │
└───────────┬──────────────┘   └───────────────────────────────┘
            ▲
            │ periodic jobs via launchd
            │   decay    (every 1 hour)
            │   inject   (every 10 minutes)
            │   archive  (every 24 hours)
            │
┌───────────┴──────────────────────────────────────────────────┐
│ hippo CLI                                                    │
└──────────────────────────────────────────────────────────────┘
            │
            ▼
┌──────────────────────────────────────────────────────────────┐
│ Each client's global rules file carries TWO always-on blocks:│
│                                                              │
│   <!-- HIPPOCAMPUS:START -->                                 │
│     top-N fragments (confidence × recency)                   │
│   <!-- HIPPOCAMPUS:END -->                                   │
│                                                              │
│   <!-- HIPPOCAMPUS:WORKING:START -->                         │
│     current session ledger (goal / asks / dones / ...)       │
│   <!-- HIPPOCAMPUS:WORKING:END -->                           │
│                                                              │
│ Files:                                                       │
│   ~/.config/devin/AGENTS.md                                  │
│   ~/.claude/CLAUDE.md                                        │
│   ~/.cursor/rules/hippocampus.mdc                            │
│   ~/.codex/AGENTS.md                                         │
│   ~/.config/opencode/AGENTS.md                               │
│   ~/.codeium/windsurf/memories/global_rules.md               │
│   ~/.gemini/config/rules/hippocampus.md                      │
│   ~/.copilot/instructions/hippocampus.instructions.md        │
│   ~/.zcode/AGENTS.md                                         │
│   ~/.config/zed/AGENTS.md                                    │
│   ~/.pi/agent/AGENTS.md                                      │
│                                                              │
│ Each file is backed up once to <path>.pre-hippocampus.bak.   │
│                                                              │
│ Pi additionally gets a TypeScript extension at:              │
│   ~/.pi/agent/extensions/hippocampus/index.ts                │
│ which spawns the MCP server and re-exposes its tools         │
│ through Pi's native pi.registerTool() API + lifecycle hooks. │
└──────────────────────────────────────────────────────────────┘
```

---

## Design docs

- `plans/v1/` — long-term memory foundation (PRD + tasks)
- `plans/v2/` — working-memory ledger
- `plans/v3/` — working-memory iterations (shared block, auto-tag, undo, idle auto-end)
- `plans/v4/` — semantic recall (fastembed + hybrid)
- `plans/v5/` — web UI
- `plans/v6/` — sentence-transformers provider + bench
- `plans/v7/` — auto-trigger via lifecycle hooks
- `plans/v8/` — compaction-safe context re-injection + sqlite-vec roadmap
- `plans/v10/` — DB-backed LLM Wiki layer
- `plans/v11/` — shared memory: quality, project scoping, device sync
- `plans/v12/` — agent-to-agent messaging (A2A)
- `docs/ARCHITECTURE.md` — data flow, schema, injection pipeline
- `docs/RUNBOOK.md` — operations, backup/restore, debugging
- `CHANGELOG.md` — versioned changes

---

## Uninstall

```bash
# From inside the cloned repo:
bash scripts/uninstall.sh        # removes launchd agents, MCP registrations, and marker blocks

# Also drop your data (irreversible — consider backing up ~/.hippocampus first):
rm -rf ~/.hippocampus
rm -rf ~/hippocampus-vault/Fragments
```

Every rules file we touched was backed up once to `<path>.pre-hippocampus.bak`
on first mutation. Restore any of them with `cp <path>.pre-hippocampus.bak <path>`
if you ever want to revert to the original state.

---

## License

[MIT](./LICENSE) © msk

## Contributing

PRs welcome. Run `uv run pytest tests -q` before pushing; the suite should
stay green (131/131 at last count).
