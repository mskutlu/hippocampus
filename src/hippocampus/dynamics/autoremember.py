"""Autonomous remembering — detect "remember / always / never / add to rules"
phrases in a user prompt and persist the surrounding context as a fragment.

This module is the heart of V9 G5: "remember without telling things by itself".
The detection is intentionally conservative — we only fire when an explicit
trigger phrase appears, and we always include the trigger in the stored content
so the operator can audit what got remembered and why.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from hippocampus import config


# Triggers grouped so the matched group reveals which phrase fired.
TRIGGER_RE = re.compile(
    r"\b("
    r"remember\s+(?:this|that|to)?|"
    r"always(?:\s+do)?|"
    r"never(?:\s+do)?|"
    r"don'?t\s+forget|"
    r"from\s+now\s+on|"
    r"next\s+time|"
    r"add\s+(?:this|it)\s+to\s+(?:the\s+)?(?:global\s+)?rules|"
    r"add\s+to\s+(?:the\s+)?(?:global\s+)?rules|"
    r"keep\s+in\s+mind|"
    r"make\s+sure\s+(?:you|to)"
    r")\b",
    re.IGNORECASE,
)


_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-ZĞÜŞİÖÇ])")
_TAG_RE = re.compile(r"<[a-zA-Z][\w-]*>")


def is_envelope(text: str) -> bool:
    """True when the prompt is machine-generated hook/task markup, not a user sentence."""
    patterns = config.get_setting("autoremember_ignore_patterns") or []
    if isinstance(patterns, str):
        patterns = [patterns]
    return any(re.search(pat, text, re.IGNORECASE) for pat in patterns)


@dataclass
class DetectedRule:
    trigger: str           # the phrase that fired (lowercased)
    sentence: str          # the sentence containing the trigger
    context: str           # 1 sentence before + the trigger sentence + 1 sentence after
    summary: str           # short label derived from `sentence`


def _split_with_spans(text: str) -> list[tuple[int, int, str]]:
    """Split `text` into sentences while keeping exact character offsets."""
    spans: list[tuple[int, int, str]] = []
    pos = 0
    for sep in _SENT_SPLIT.finditer(text):
        spans.append((pos, sep.start(), text[pos : sep.start()]))
        pos = sep.end()
    spans.append((pos, len(text), text[pos:]))
    return spans


def detect(prompt: str) -> Optional[DetectedRule]:
    """Return a DetectedRule iff `prompt` contains an autoremember trigger."""
    if not prompt or len(prompt.strip()) < int(config.get_setting("autoremember_min_chars") or 0):
        return None

    text = prompt.strip()
    if is_envelope(text):
        return None
    m = TRIGGER_RE.search(text)
    if m is None:
        return None
    trigger = m.group(1).lower()

    # Locate the sentence containing the trigger using exact string offsets.
    spans = _split_with_spans(text)
    sentences = [s for _, _, s in spans]
    trigger_idx = 0
    for i, (_start, end, _s) in enumerate(spans):
        if m.start() < end:
            trigger_idx = i
            break

    sentence = sentences[trigger_idx].strip()
    max_len = int(config.get_setting("autoremember_max_sentence_chars") or 0)
    if (max_len and len(sentence) > max_len) or _TAG_RE.search(sentence):
        return None
    ctx_before = sentences[trigger_idx - 1].strip() if trigger_idx > 0 else ""
    ctx_after = sentences[trigger_idx + 1].strip() if trigger_idx + 1 < len(sentences) else ""
    context = " ".join(p for p in (ctx_before, sentence, ctx_after) if p)

    # Summary = first 120 chars of the trigger sentence, prefixed with the trigger.
    summary_body = sentence[:140]
    summary = f"Rule ({trigger}): {summary_body}".strip()
    return DetectedRule(trigger=trigger, sentence=sentence, context=context, summary=summary)


def auto_remember_from_prompt(prompt: str, *, client: str = "unknown") -> dict | None:
    """If the prompt fires an autoremember trigger, persist a fragment.

    Returns the created fragment dict, or None if no trigger / disabled / dedup.
    Dedup: skip if a fragment with identical `summary` already exists.
    """
    if not bool(config.get_setting("autoremember_enabled")):
        return None
    rule = detect(prompt)
    if rule is None:
        return None

    # Defer imports to keep this module light
    from hippocampus.services import memory as memory_svc
    from hippocampus.storage.db import get_ro_conn

    # Dedup by summary text
    with get_ro_conn() as conn:
        dup = conn.execute(
            "SELECT 1 FROM fragments WHERE trim(summary) = ? LIMIT 1",
            (rule.summary.strip(),),
        ).fetchone()
    if dup is not None:
        return None

    tags = ["auto-remembered", client]
    res = memory_svc.remember(
        content=rule.context,
        summary=rule.summary,
        tags=tags,
        source_type="auto-remembered",
        source_ref=f"prompt:{client}",
        pinned=False,
    )
    return res.get("fragment")
