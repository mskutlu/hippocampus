"""Materialize database-backed wiki pages to markdown files."""

from __future__ import annotations

import hashlib
from pathlib import Path

from hippocampus.wiki import frontmatter, storage, workspace
from hippocampus.wiki.models import WikiProject


def _render_page(page) -> str:
    meta = dict(page.frontmatter)
    meta.setdefault("title", page.title)
    meta.setdefault("type", page.page_type)
    meta.setdefault("status", page.status)
    meta.setdefault("sources", page.sources)
    return frontmatter.render_frontmatter(meta, page.markdown)


def _write_if_changed(path: Path, text: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        old = path.read_text(encoding="utf-8")
        if hashlib.sha256(old.encode()).hexdigest() == hashlib.sha256(text.encode()).hexdigest():
            return False
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


def _resolve_export_path(root_resolved: Path, page_path: str) -> Path:
    """Resolve `page_path` inside `root_resolved`, rejecting directory traversal."""
    out_resolved = (root_resolved / page_path).resolve()
    if not out_resolved.is_relative_to(root_resolved):
        raise ValueError(f"path escapes export root: {page_path}")
    return out_resolved


def materialize(project: WikiProject) -> dict:
    if not project.export_root:
        return {"ok": False, "reason": "missing_export_root", "written_paths": []}
    root = Path(project.export_root)
    workspace.ensure_dirs(str(root))
    root_resolved = root.resolve()
    written: list[str] = []
    for page in storage.list_pages(project.id):
        out = _resolve_export_path(root_resolved, page.path)
        if _write_if_changed(out, _render_page(page)):
            written.append(str(out))
    return {"ok": True, "project": project.to_dict(), "export_root": str(root), "written_paths": written}


def drift(project: WikiProject) -> list[dict]:
    if not project.export_root:
        return []
    root_resolved = Path(project.export_root).resolve()
    issues: list[dict] = []
    for page in storage.list_pages(project.id):
        path = _resolve_export_path(root_resolved, page.path)
        if not path.exists():
            continue
        exported = path.read_text(encoding="utf-8")
        expected = _render_page(page)
        if hashlib.sha256(exported.encode()).hexdigest() != hashlib.sha256(expected.encode()).hexdigest():
            issues.append({"page_id": page.id, "path": page.path})
    return issues

