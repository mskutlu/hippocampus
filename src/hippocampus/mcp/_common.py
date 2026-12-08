"""Shared internal helpers for MCP tool modules."""

from __future__ import annotations

from hippocampus.services.memory import (
    FRAGMENT_ID_RE,
    active_session_id as _active_session_id,
    as_dict as _as_dict,
    client_from_env as _client_from_env,
    client_name as _client_name,
    current_project as _current_project,
    ensure_bootstrapped as _ensure_bootstrapped,
)

__all__ = [
    "FRAGMENT_ID_RE",
    "_active_session_id",
    "_as_dict",
    "_client_from_env",
    "_client_name",
    "_current_project",
    "_ensure_bootstrapped",
]
