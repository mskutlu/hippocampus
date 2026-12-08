"""Centralised configuration for Hippocampus.

All paths and biological-model constants live here so tests can override them
via environment variables without editing code.

User-mutable settings (mode toggles, timers) are persisted in
`~/.hippocampus/config.json`. Env vars always win over the JSON file so tests
and ad-hoc overrides stay easy.
"""

from __future__ import annotations

import json
import re
import os
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

HOME = Path.home()

# Runtime state: DB, logs, backups, per-client session pointer files.
HIPPOCAMPUS_HOME = Path(os.environ.get("HIPPOCAMPUS_HOME", HOME / ".hippocampus"))

# Human-browsable mirror of every fragment as a markdown note.
# Default: ~/hippocampus-vault/ so the mirror lives in a dedicated directory.
# Users who already have an Obsidian vault (e.g. ~/my-vault/) can point
# Hippocampus at it by setting HIPPOCAMPUS_VAULT in their shell env:
#   export HIPPOCAMPUS_VAULT="$HOME/my-vault"
VAULT_HOME = Path(os.environ.get("HIPPOCAMPUS_VAULT", HOME / "hippocampus-vault"))
FRAGMENTS_DIR = VAULT_HOME / "Fragments"
FRAGMENTS_ARCHIVE_DIR = FRAGMENTS_DIR / ".archive"

DB_PATH = HIPPOCAMPUS_HOME / "hippocampus.db"
LOG_DIR = HIPPOCAMPUS_HOME / "logs"
BACKUPS_DIR = HIPPOCAMPUS_HOME / "backups"
SESSION_POINTER_DIR = HIPPOCAMPUS_HOME / "sessions"
INJECTION_FILE = HIPPOCAMPUS_HOME / "_HIPPOCAMPUS_CONTEXT.md"
EVENTS_LOG = LOG_DIR / "events.jsonl"

# ---------------------------------------------------------------------------
# Biological-model constants (defaults match the spec)
# ---------------------------------------------------------------------------

BOOST_DELTA: float = 0.015          # confidence += on recall / get_fragment
DECAY_DELTA: float = 0.002          # confidence -= per decay cycle if unused
FEEDBACK_DELTA: float = 0.02        # confidence -= on forget()
CONFIDENCE_INIT: float = 0.5        # new fragments
CONFIDENCE_MIN: float = 0.0
CONFIDENCE_MAX: float = 1.0

# Auto-prune threshold: below this for ARCHIVE_GRACE_DAYS and the fragment is
# archived (moved to vault/Fragments/.archive and removed from SQLite).
ARCHIVE_THRESHOLD: float = 0.05
ARCHIVE_GRACE_DAYS: int = 7

# Ranking: score = CONF*w_conf + recency*w_recency   (weights must sum to 1.0)
RECENCY_HALFLIFE_DAYS: float = 14.0
RANK_W_CONFIDENCE: float = 0.7
RANK_W_RECENCY: float = 0.3

# Injection defaults
TOP_N_DEFAULT: int = 15
INJECTION_SUMMARY_MAX_CHARS: int = 200

# Session semantics
SESSION_STALE_HOURS: int = 24       # auto-close sessions older than this

# Marker blocks for automatic injection into client rules files. Hippocampus
# owns everything between START and END; anything outside is preserved.
#
# There are two independent blocks:
#   * The "long-term" block renders top-N fragments (confidence × recency).
#   * The "working" block renders the current session's ledger (asks, dones,
#     decisions, blockers) so the AI keeps task context across compaction.
INJECTION_MARKER_START = "<!-- HIPPOCAMPUS:START -->"
INJECTION_MARKER_END = "<!-- HIPPOCAMPUS:END -->"

WORKING_MARKER_START = "<!-- HIPPOCAMPUS:WORKING:START -->"
WORKING_MARKER_END = "<!-- HIPPOCAMPUS:WORKING:END -->"

# Working-block rendering caps
WORKING_MAX_ASKS: int = 10
WORKING_MAX_DONES: int = 10
WORKING_MAX_NEXT: int = 5
WORKING_MAX_NOTES: int = 5
WORKING_CONTENT_MAX_CHARS: int = 220


def ensure_dirs() -> None:
    """Create all runtime directories if missing. Idempotent."""
    for p in (
        HIPPOCAMPUS_HOME,
        LOG_DIR,
        BACKUPS_DIR,
        SESSION_POINTER_DIR,
    ):
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
        p.chmod(0o700)
    for p in (
        FRAGMENTS_DIR,
        FRAGMENTS_ARCHIVE_DIR,
    ):
        p.mkdir(parents=True, exist_ok=True)
    for p in (DB_PATH, _CONFIG_FILE, INJECTION_FILE, EVENTS_LOG):
        secure_file(p)


def secure_file(path: Path) -> None:
    if path.exists():
        path.chmod(0o600)


# ---------------------------------------------------------------------------
# User-mutable runtime settings (persisted in ~/.hippocampus/config.json)
# ---------------------------------------------------------------------------

_CONFIG_FILE = HIPPOCAMPUS_HOME / "config.json"

_DEFAULTS: dict[str, Any] = {
    "working_block_mode": "per_client",   # {"per_client", "shared"}
    "auto_end_idle_minutes": 60,          # was None; v1.6.0 enables by default
    "embedding_provider": "fastembed",    # fastembed | sentence-transformers
    "embedding_model": "BAAI/bge-small-en-v1.5",
    "embedding_truncate_dim": None,       # Matryoshka truncation (int) or None
    "embedding_trust_remote_code": False,
    "semantic_weight": 0.5,                # 0.0 = FTS only, 1.0 = semantic only
    # V8 — compaction-safe context re-injection via lifecycle hooks
    "hook_inject_working": True,           # UserPromptSubmit / SessionStart / PostCompaction
    "hook_inject_fragments": True,         # include top-N long-term fragments
    "hook_fragment_limit": 5,              # max fragments per hook payload
    "hook_inject_budget_chars": 3500,      # hard cap on hook additionalContext
    "rules_fragment_limit": 5,             # global fragments in rules files (~500 tokens)
    # V9 — passive autonomy + biology recalibration
    "decay_skip_recent_days": 30,          # don't decay fragments accessed in last N days
    "auto_distill_min_entries": 3,         # idle session must have >= N entries to distill
    "auto_pin_access_threshold": 50,       # auto-pin a fragment after N accesses
    "log_progress_recall_boost_k": 1,      # how many semantic hits to boost per log_progress
    "log_progress_recall_min_score": 0.65, # min semantic score to qualify
    "cluster_boost_factor": 0.10,          # neighbor boost = BOOST_DELTA * factor
    "pin_rank_bonus": 0.03,                # ranking bonus; pin protects from decay but does not dominate
    "tag_canonicalize_threshold": 0.85,    # difflib ratio above this -> use existing tag
    "dedup_cosine_threshold": 0.95,        # hippo dedup: pairs above this are duplicates
    "remember_similar_threshold": 0.85,    # remember: report same-project hits above this
    "autoremember_enabled": True,          # UserPromptSubmit pattern-detect
    "autoremember_min_chars": 60,          # skip short prompts (no rule body)
    "autoremember_ignore_patterns": [      # V11: never remember hook envelopes
        r"^\s*<",
        r"<task-notification>",
        r"<system-reminder>",
        r"<task-id>",
    ],
    "autoremember_max_sentence_chars": 300, # V11: trigger sentence must be short
    "distill_max_chars": 4000,             # V11: cap on session-summary fragments
    "feedback_retention_days": 90,         # V11: daily prune of feedback_log
    "session_cleanup_age_hours": 24,       # V11: delete empty sessions older than this
    "sync_enabled": False,                 # V11: push/pull after each `hippo inject`
    "sync_url": None,                      # e.g. http://desktop.tailnet:7879
    "sync_token": None,                    # bearer token shared with the server
    "sync_server_token": None,             # server side; `hippo sync token` generates it
    "sync_require_device_tokens": False,
    "sync_e2e_key": None,
    "recall_candidate_penalty": 0.5,
    "recall_graph_boost": 0.15,
    "recall_graph_hops": 1,
    "inferred_negation_enabled": True,     # auto-forget on negation
    "inferred_negation_window_turns": 2,   # only consider last N turns for the cite-target
    "observe_default_confidence": 0.30,    # hippo observe starts fragments here (vs 0.50)
    # V11 — compaction-safe goal anchoring + per-session handoff documents
    "handoff_enabled": True,
    "handoff_dir": str(HIPPOCAMPUS_HOME / "handoffs"),
    # V10 — DB-backed LLM Wiki layer
    "wiki_enabled": False,
    "wiki_default_export_root": str(VAULT_HOME / "Wiki"),
    "wiki_materialize_default": False,
    "wiki_query_limit": 8,
    "wiki_lint_strict": False,
    "backup_retention_count": 14,
    "transcript_capture_enabled": False,
    "transcript_retention_days": 30,
    "confidence_model": "access",          # access | evidence
    "evidence_helped_weak": 0.02,
    "evidence_helped_medium": 0.05,
    "evidence_helped_strong": 0.15,
    "evidence_hurt_weak": 0.04,
    "evidence_hurt_medium": 0.08,
    "evidence_hurt_strong": 0.20,
    "evidence_implicit_ceiling": 0.70,     # weak helped skipped at/above this
    "evidence_correction_max_targets": 3,
    "auto_pin_min_helped": 3,
    "rebase_compress": 0.5,
    "a2a_enabled": False,                  # agent-to-agent messaging (HIPPOCAMPUS_A2A_ENABLED overrides)
    "a2a_max_hops": 3,
    "a2a_max_thread_msgs": 20,
    "a2a_max_auto_run": 15,                # consecutive automatic (not human-steered) messages per thread
    "a2a_rate_per_min": 30,
    "a2a_peer_turn_ttl_s": 900,            # a peer turn without a Stop hook expires after this
    "a2a_busy_idle_s": 180,                # push gating: a turn with no tool call for this long (Esc skips Stop) counts as idle
    "a2a_auto_answer": True,               # standing user authorization to reply() to own-device messages
    "claude_code_plugin": False,           # hippo register claude-code --plugin: MCP comes from the plugin, not ~/.claude.json
    "a2a_peer_policy": {},                 # address or client@device -> "answer" | "act"
}


_OPTIONAL_INT_KEYS = frozenset({"embedding_truncate_dim", "auto_end_idle_minutes"})
_CONFIG_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _load_file_config() -> dict[str, Any]:
    path_str = str(_CONFIG_FILE)
    try:
        st = _CONFIG_FILE.stat()
    except FileNotFoundError:
        for old_key in [k for k in _CONFIG_CACHE if k[0] == path_str]:
            _CONFIG_CACHE.pop(old_key, None)
        return {}
    cache_key = (path_str, st.st_mtime_ns, st.st_size)
    cached = _CONFIG_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)
    try:
        data = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    for old_key in [k for k in _CONFIG_CACHE if k[0] == path_str]:
        _CONFIG_CACHE.pop(old_key, None)
    _CONFIG_CACHE[cache_key] = data
    return dict(data)


def _env_override(key: str, default: Any) -> Any:
    """Map config key to env var name (HIPPO_<UPPER>) and coerce types."""
    env_key = "HIPPO_" + key.upper()
    raw = os.environ.get(env_key)
    if raw is None:
        return default
    if isinstance(default, bool):
        return raw.lower() in {"1", "true", "yes", "on"}
    if isinstance(default, float):
        try:
            return float(raw)
        except ValueError:
            return raw
    if isinstance(default, int):
        try:
            return int(raw)
        except ValueError:
            return raw
    if isinstance(default, (list, dict)):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    if default is None and key in _OPTIONAL_INT_KEYS:
        try:
            return int(raw)
        except ValueError:
            return raw
    return raw


def get_setting(key: str) -> Any:
    """Return effective value: env var > config file > built-in default."""
    file_cfg = _load_file_config()
    default = _DEFAULTS.get(key)
    value = file_cfg.get(key, default)
    return _env_override(key, value)


def set_setting(key: str, value: Any) -> None:
    """Persist a setting in `config.json`. Unknown keys are allowed."""
    if isinstance(value, str) and value.endswith(REDACTED_MARK):  # a masked value echoed back would destroy the secret
        raise ValueError(f"refusing to store redacted value for {key!r}")
    ensure_dirs()
    data = _load_file_config()
    data[key] = value
    _CONFIG_FILE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    secure_file(_CONFIG_FILE)
    path_str = str(_CONFIG_FILE)
    for old_key in [k for k in _CONFIG_CACHE if k[0] == path_str]:
        _CONFIG_CACHE.pop(old_key, None)
    try:
        st = _CONFIG_FILE.stat()
        _CONFIG_CACHE[(path_str, st.st_mtime_ns, st.st_size)] = dict(data)
    except OSError:
        pass


def all_settings() -> dict[str, Any]:
    """Effective settings (env + file + defaults) for `hippo config show`."""
    return {k: get_setting(k) for k in _DEFAULTS}


_SECRET_KEY = re.compile(r"token|secret|password|api_key|e2e_key", re.I)


REDACTED_MARK = "…(redacted)"


def redacted(settings: dict[str, Any]) -> dict[str, Any]:
    """Copy of `settings` with secret string values masked (first 4 chars + marker)."""
    return {
        k: (f"{v[:4]}{REDACTED_MARK}" if isinstance(v, str) and v and _SECRET_KEY.search(k) else v)
        for k, v in settings.items()
    }


def config_path() -> Path:
    return _CONFIG_FILE
