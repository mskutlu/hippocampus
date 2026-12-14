"""FastAPI backend for the Hippocampus web UI.

Mounts static files, exposes a thin JSON API around
`hippocampus.mcp.tools`, and serves a tiny SPA.

Runs on 127.0.0.1 by default. Same-origin + a random token in the
`X-Hippo-Token` header guards mutations. This is a defence-in-depth
measure — it does not replace binding to loopback.
"""

from __future__ import annotations

import logging
import secrets
import webbrowser
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Literal
from urllib.parse import urlparse

try:
    from fastapi import Body, FastAPI, HTTPException, Header, Query, Request
    from fastapi.responses import FileResponse, JSONResponse, Response
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, Field
    import uvicorn
    FASTAPI_AVAILABLE = True
except ImportError as exc:  # noqa: F841
    FASTAPI_AVAILABLE = False


from hippocampus import __version__, config
from hippocampus.mcp import tools
from hippocampus.storage import feedback as feedback_store

log = logging.getLogger("hippocampus.web")

CSRF_TOKEN = secrets.token_urlsafe(32)
MAX_REQUEST_BYTES = 1_000_000
_RESTRICTED_CONFIG_KEYS = frozenset({
    "a2a_peer_policy",
    "a2a_enabled",
    "sync_url",
    "sync_token",
    "sync_server_token",
    "sync_e2e_key",
    "sync_require_device_tokens",
})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CSP_HEADER = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'"
)


# ---------------------------------------------------------------------------
# Pydantic request models (module-scope so FastAPI's type-adapter resolves them)
# ---------------------------------------------------------------------------

if FASTAPI_AVAILABLE:
    class RememberBody(BaseModel):
        content: str = Field(min_length=1, max_length=100_000)
        summary: str | None = Field(default=None, max_length=500)
        tags: list[str] = Field(default_factory=list, max_length=50)
        source_type: str = Field(default="web", min_length=1, max_length=100)
        source_ref: str | None = Field(default=None, max_length=2_000)
        pinned: bool = False

    class MarkBody(BaseModel):
        useful: bool
        reason: str | None = Field(default=None, max_length=500)

    class ForgetBody(BaseModel):
        reason: str | None = Field(default=None, max_length=1_000)

    class RecallBody(BaseModel):
        query: str = Field(min_length=1, max_length=10_000)
        limit: int = Field(default=5, ge=1, le=50)
        min_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
        context_tag: str | None = Field(default=None, max_length=100)

    class ProgressLogBody(BaseModel):
        kind: Literal["ask", "done", "decision", "blocker", "next", "goal", "note"]
        content: str = Field(min_length=1, max_length=10_000)
        details: str | None = Field(default=None, max_length=100_000)
        client: str | None = Field(default=None, max_length=100)

    class ProgressEndBody(BaseModel):
        client: str | None = Field(default=None, max_length=100)
        distill: bool = False
        summary: str | None = Field(default=None, max_length=10_000)
        tags: list[str] = Field(default_factory=list, max_length=50)

    class ProgressUndoBody(BaseModel):
        client: str | None = Field(default=None, max_length=100)

    class ReindexBody(BaseModel):
        force: bool = False
        batch: int = Field(default=64, ge=1, le=1_000)

    class ConfigBody(BaseModel):
        key: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_]*$")
        value: Any

    class FragmentUpdateBody(BaseModel):
        content: str | None = Field(default=None, max_length=100_000)
        summary: str | None = Field(default=None, max_length=500)
        tags: list[str] | None = Field(default=None, max_length=50)
        project: str | None = Field(default=None, max_length=64)

    class SupersedeBody(BaseModel):
        replacement_id: str = Field(min_length=1, max_length=100)

    class WikiQueryBody(BaseModel):
        question: str = Field(min_length=1, max_length=10_000)
        project: str | None = Field(default=None, max_length=200)
        limit: int = Field(default=8, ge=1, le=50)


def _require_token(request: "Request", x_hippo_token: str | None) -> None:
    """Reject unauthenticated mutations. GETs are open; POSTs/DELETEs need the token."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # Allow /api/csrf so the UI can fetch the token on first load.
    if request.url.path == "/api/csrf":
        return
    if not secrets.compare_digest(x_hippo_token or "", CSRF_TOKEN):
        raise HTTPException(status_code=403, detail="invalid X-Hippo-Token")


def _parse_host(raw: str | None) -> str:
    """Extract lowercase hostname from a Host/netloc header, or '' if malformed."""
    val = (raw or "").strip().lower()
    if not val or any(ch in val for ch in ("@", "/", "\\", "?", "#", " ", "\t", "\r", "\n")):
        return ""
    if val.startswith("["):
        end = val.find("]")
        if end == -1:
            return ""
        host = val[1:end]
        rest = val[end + 1 :]
        if rest and not (rest.startswith(":") and len(rest) > 1 and rest[1:].isdigit()):
            return ""
        return host
    if val.count(":") == 1:
        host, port = val.split(":", 1)
        if not port.isdigit():
            return ""
        return host
    if ":" in val:
        try:
            from ipaddress import ip_address

            ip_address(val)
            return val
        except ValueError:
            return ""
    return val


def _apply_security_headers(response: "Response") -> "Response":
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = _CSP_HEADER
    return response


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        from ipaddress import ip_address

        return ip_address(host).is_loopback
    except ValueError:
        return False


def _resolve_wiki_project(project: str | None):
    """Resolve a wiki project by id, exact project_key, or derived slug."""
    from hippocampus.wiki import projects as wiki_projects, storage as wiki_storage

    if project:
        for candidate in wiki_storage.list_projects(limit=1000):
            if candidate.id == project or candidate.project_key == project:
                return candidate
        return wiki_projects.get_project(project)
    return wiki_projects.get_project(None)


def _a2a_set_paused(paused: bool) -> dict[str, Any]:
    """Toggle A2A pause state locally and forward to a configured sync hub."""
    from hippocampus.a2a import client as a2a_client, store as a2a_store

    db = a2a_store.db_path()
    a2a_store.set_paused(db, paused)
    route = "/v1/a2a/pause" if paused else "/v1/a2a/resume"
    if (config.get_setting("sync_url") or "").strip() and (config.get_setting("sync_token") or "").strip():
        try:
            hub_res = a2a_client.Mailbox()._call("POST", route)
            return {"paused": paused, **hub_res}
        except a2a_store.A2AError as exc:
            return {"paused": paused, "hub_error": f"{exc.status} {exc.reason}"}
    return {"paused": paused}


def create_app(allowed_hosts: Iterable[str] | None = None) -> "FastAPI":
    if not FASTAPI_AVAILABLE:
        raise RuntimeError(
            "FastAPI is not installed. "
            "Run `uv pip install -e '.[web]'` to enable the web UI."
        )

    allowed = set(_LOOPBACK_HOSTS) | {"testserver"}
    if allowed_hosts:
        for h in allowed_hosts:
            parsed = _parse_host(h)
            if parsed:
                allowed.add(parsed)
    _allowed_hosts = frozenset(allowed)

    app = FastAPI(title="Hippocampus", version=__version__)

    static_dir = Path(__file__).parent / "static"

    @app.middleware("http")
    async def auth_and_log(request: Request, call_next):
        host_header = (request.headers.get("host") or "").strip().lower()
        parsed_host = _parse_host(host_header)
        if not parsed_host or parsed_host not in _allowed_hosts:
            return _apply_security_headers(
                JSONResponse(status_code=403, content={"detail": "invalid Host header"})
            )
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin is not None:
                parsed_origin = urlparse(origin)
                origin_netloc = parsed_origin.netloc.lower()
                origin_host = _parse_host(origin_netloc)
                if (
                    parsed_origin.scheme not in ("http", "https")
                    or not origin_host
                    or origin_netloc != host_header
                ):
                    return _apply_security_headers(
                        JSONResponse(status_code=403, content={"detail": "cross-origin request rejected"})
                    )
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_REQUEST_BYTES:
                    return _apply_security_headers(
                        JSONResponse(status_code=413, content={"detail": "request body too large"})
                    )
            except ValueError:
                return _apply_security_headers(
                    JSONResponse(status_code=400, content={"detail": "invalid content-length"})
                )
        try:
            _require_token(request, request.headers.get("X-Hippo-Token"))
        except HTTPException as e:
            return _apply_security_headers(
                JSONResponse(status_code=e.status_code, content={"detail": e.detail})
            )
        raw = await request.body()
        if len(raw) > MAX_REQUEST_BYTES:
            return _apply_security_headers(
                JSONResponse(status_code=413, content={"detail": "request body too large"})
            )
        response = await call_next(request)
        _apply_security_headers(response)
        log.info("%s %s -> %s", request.method, request.url.path, response.status_code)
        return response

    # ------------------------------------------------------------------
    # CSRF / meta
    # ------------------------------------------------------------------

    @app.get("/api/csrf")
    def csrf() -> dict:
        return {"token": CSRF_TOKEN}

    # ------------------------------------------------------------------
    # Stats / top
    # ------------------------------------------------------------------

    @app.get("/api/stats")
    def api_stats() -> dict:
        return tools.get_stats()

    @app.get("/api/health")
    def api_health(duplicates: bool = False) -> dict:
        from hippocampus import maintenance

        return maintenance.health_snapshot(include_duplicates=duplicates)

    @app.get("/api/top")
    def api_top(limit: int | None = Query(default=None, ge=1, le=100)) -> dict:
        return tools.top_fragments(limit=limit)

    # ------------------------------------------------------------------
    # Fragments
    # ------------------------------------------------------------------

    @app.get("/api/fragments")
    def api_fragments(
        tag: str | None = Query(default=None, max_length=100),
        min_confidence: float = Query(default=0.0, ge=0.0, le=1.0),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        project: str | None = Query(default=None, max_length=64),
    ) -> dict:
        scope = "all"
        if project == "global":
            scope, project = "global", None
        elif project:
            scope = "project"
        res = tools.list_fragments(
            tag=tag,
            min_confidence=min_confidence,
            limit=max(10_000, offset + limit),
            project=project,
            scope=scope,
        )
        all_fragments = res["fragments"]
        if tag and min_confidence > 0.0:
            all_fragments = [f for f in all_fragments if f.get("confidence", 0.0) >= min_confidence]
        total = len(all_fragments)
        sliced = all_fragments[offset : offset + limit]
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "count": len(sliced),
            "fragments": sliced,
        }

    @app.get("/api/projects")
    def api_projects() -> dict:
        from hippocampus import projects
        from hippocampus.storage import fragments as F

        return {"projects": projects.load(), "fragments": F.project_counts()}

    @app.get("/api/fragments/{fragment_id}")
    def api_fragment_get(fragment_id: str) -> dict:
        out = tools.get_fragment(fragment_id, boost_on_read=False)
        if not out.get("found"):
            raise HTTPException(status_code=404, detail="fragment not found")
        return out

    @app.post("/api/fragments")
    def api_fragment_create(body: RememberBody = Body(...)) -> dict:
        return tools.remember(
            content=body.content,
            summary=body.summary,
            tags=body.tags,
            source_type=body.source_type,
            source_ref=body.source_ref,
            pinned=body.pinned,
        )

    @app.patch("/api/fragments/{fragment_id}")
    def api_fragment_update(fragment_id: str, body: FragmentUpdateBody = Body(...)) -> dict:
        from hippocampus.storage import fragments as frag_store

        tools._ensure_bootstrapped()
        existing = frag_store.get(fragment_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="fragment not found")

        update_kwargs: dict[str, Any] = {}
        if body.content is not None:
            stripped_content = body.content.strip()
            if not stripped_content:
                raise HTTPException(status_code=422, detail="content cannot be empty")
            update_kwargs["content"] = stripped_content

        if body.summary is not None:
            update_kwargs["summary"] = body.summary.strip()

        if "project" in body.model_fields_set:
            if body.project is None or not body.project.strip():
                update_kwargs["project"] = None
            else:
                update_kwargs["project"] = body.project.strip()

        if body.tags is not None:
            cleaned = frag_store.clean_tags(body.tags)
            target_tags = cleaned
            if cleaned:
                try:
                    from hippocampus.storage import tag_canonical

                    target_tags = tag_canonical.canonicalize(cleaned)
                except Exception:
                    target_tags = list(cleaned)
            target_set = set(target_tags)
            existing_set = set(existing.tags or [])
            update_kwargs["remove_tags"] = [t for t in existing_set if t not in target_set]
            update_kwargs["add_tags"] = [t for t in target_tags if t not in existing_set]

        if update_kwargs:
            updated = frag_store.update_fields(fragment_id, **update_kwargs)
            if updated is None:
                raise HTTPException(status_code=404, detail="fragment not found")
            if "content" in update_kwargs or "summary" in update_kwargs or "add_tags" in update_kwargs:
                try:
                    from hippocampus.embeddings import search as semantic_search

                    semantic_search.upsert_for_fragment(fragment_id)
                except Exception:
                    pass
        else:
            updated = existing

        return {"found": True, "fragment": updated.to_dict()}

    @app.post("/api/fragments/{fragment_id}/supersede")
    def api_fragment_supersede(fragment_id: str, body: SupersedeBody = Body(...)) -> dict:
        replacement_id = body.replacement_id.strip()
        if not replacement_id:
            raise HTTPException(status_code=422, detail="replacement_id is required")
        try:
            return tools.supersede(fragment_id, replacement_id)
        except ValueError as exc:
            msg = str(exc)
            status = 404 if "not found" in msg else 400
            raise HTTPException(status_code=status, detail=msg)

    @app.post("/api/fragments/{fragment_id}/pin")
    def api_pin(fragment_id: str) -> dict:
        return tools.pin(fragment_id)

    @app.post("/api/fragments/{fragment_id}/unpin")
    def api_unpin(fragment_id: str) -> dict:
        return tools.unpin(fragment_id)

    @app.post("/api/fragments/{fragment_id}/mark")
    def api_mark(fragment_id: str, body: MarkBody = Body(...)) -> dict:
        return tools.mark(fragment_id, useful=body.useful, reason=body.reason)

    # ------------------------------------------------------------------
    # Review queue & radar
    # ------------------------------------------------------------------

    @app.get("/api/review")
    def api_review(
        limit: int = Query(default=50, ge=1, le=500),
        source_type: str | None = Query(default=None, max_length=100),
        neighbors: int = Query(default=5, ge=0, le=20),
        threshold: float = Query(default=0.7, ge=0.0, le=1.0),
    ) -> dict:
        from hippocampus.services import memory as memory_svc
        from hippocampus.storage import fragments as frag_store

        tools._ensure_bootstrapped()
        candidates = frag_store.list_candidates(limit=limit, source_type=source_type or None)
        pools: dict[str | None, set[str]] = {}
        items: list[dict[str, Any]] = []
        for f in candidates:
            entry = f.to_dict()
            if neighbors > 0:
                if f.project not in pools:
                    pools[f.project] = frag_store.curated_ids(f.project)
                found_neighbors = memory_svc.similar_fragments(
                    f,
                    limit=neighbors,
                    threshold=threshold,
                    allowed_ids=pools[f.project],
                    detail=True,
                )
                entry["review_neighbors"] = found_neighbors or []
            else:
                entry["review_neighbors"] = []
            items.append(entry)
        return {"count": len(items), "candidates": items}

    @app.post("/api/review/{fragment_id}/approve")
    def api_review_approve(fragment_id: str) -> dict:
        from hippocampus.storage import fragments as frag_store

        tools._ensure_bootstrapped()
        updated = frag_store.update_fields(fragment_id, review_state="approved")
        if updated is None:
            raise HTTPException(status_code=404, detail="fragment not found")
        feedback_store.log(fragment_id, "approve")
        return {"approved": True, "fragment": updated.to_dict()}

    @app.post("/api/review/{fragment_id}/reject")
    def api_review_reject(fragment_id: str) -> dict:
        from hippocampus.storage import fragments as frag_store

        tools._ensure_bootstrapped()
        frag = frag_store.get(fragment_id)
        if frag is None:
            raise HTTPException(status_code=404, detail="fragment not found")
        feedback_store.log(fragment_id, "archive", reason="review-reject")
        if frag.source_type in frag_store.REJECTABLE_SOURCE_TYPES:
            frag_store.record_rejection(frag)
        removed = frag_store.delete(fragment_id)
        return {"rejected": True, "deleted": removed, "fragment_id": fragment_id}

    @app.get("/api/radar")
    def api_radar(
        low: float = Query(default=0.80, ge=0.0, le=1.0),
        high: float = Query(default=0.95, ge=0.0, le=1.0),
        limit: int = Query(default=25, ge=1, le=200),
    ) -> dict:
        if low > high:
            raise HTTPException(status_code=422, detail="low must be <= high")
        from hippocampus import maintenance

        tools._ensure_bootstrapped()
        return maintenance.radar(low=low, high=high, limit=limit)

    @app.get("/api/triage")
    def api_triage(limit: int = Query(default=100, ge=1, le=500)) -> dict:
        from hippocampus.storage.db import get_ro_conn

        with get_ro_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, summary, confidence, accessed, pinned, source_type,
                       length(content) AS size, created_at, last_accessed_at
                FROM fragments ORDER BY accessed DESC, confidence DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return {"count": len(rows), "fragments": [dict(r) for r in rows]}

    @app.post("/api/fragments/{fragment_id}/forget")
    def api_forget(fragment_id: str, body: ForgetBody = Body(default_factory=ForgetBody)) -> dict:
        return tools.forget(fragment_id, reason=body.reason)

    @app.delete("/api/fragments/{fragment_id}")
    def api_fragment_delete(fragment_id: str) -> dict:
        from hippocampus.storage import fragments as F

        removed = F.delete(fragment_id)
        return {"deleted": removed, "fragment_id": fragment_id}

    # ------------------------------------------------------------------
    # Recall (hybrid)
    # ------------------------------------------------------------------

    @app.post("/api/recall")
    def api_recall(body: RecallBody = Body(...)) -> dict:
        return tools.recall(
            query=body.query,
            limit=body.limit,
            min_confidence=body.min_confidence,
            context_tag=body.context_tag,
        )

    # ------------------------------------------------------------------
    # Working memory
    # ------------------------------------------------------------------

    @app.get("/api/progress")
    def api_progress(
        client: str | None = Query(default=None, max_length=100),
        full: bool = False,
    ) -> dict:
        return tools.get_progress(client=client, full=full)

    @app.post("/api/progress")
    def api_progress_log(body: ProgressLogBody = Body(...)) -> dict:
        return tools.log_progress(
            kind=body.kind,
            content=body.content,
            details=body.details,
            client=body.client,
        )

    @app.post("/api/progress/end")
    def api_progress_end(body: ProgressEndBody = Body(default_factory=ProgressEndBody)) -> dict:
        return tools.end_progress(
            distill_to_fragment=body.distill,
            summary=body.summary,
            tags=body.tags,
            client=body.client,
        )

    @app.post("/api/progress/undo")
    def api_progress_undo(body: ProgressUndoBody = Body(default_factory=ProgressUndoBody)) -> dict:
        return tools.undo_last_entry(client=body.client)

    @app.get("/api/clients")
    def api_clients() -> dict:
        from hippocampus.clients import registry

        return {
            "clients": [c.name for c in registry.CLIENTS],
            "labels": {c.name: c.label for c in registry.CLIENTS},
        }

    @app.get("/api/handoff")
    def api_handoff(client: str | None = Query(default=None, max_length=100)) -> dict:
        return tools.get_handoff(client=client)

    @app.get("/api/transcript")
    def api_transcript(
        client: str | None = Query(default=None, max_length=100),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict:
        return tools.get_transcript(client=client, limit=limit)

    # ------------------------------------------------------------------
    # Wiki browser
    # ------------------------------------------------------------------

    @app.get("/api/wiki/projects")
    def api_wiki_projects() -> dict:
        from hippocampus.wiki import storage as wiki_storage

        tools._ensure_bootstrapped()
        projs = wiki_storage.list_projects(limit=500)
        return {"count": len(projs), "projects": [p.to_dict() for p in projs]}

    @app.get("/api/wiki/pages")
    def api_wiki_pages(
        project: str | None = Query(default=None, max_length=200),
        page_type: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=1000, ge=1, le=5000),
    ) -> dict:
        from hippocampus.wiki import storage as wiki_storage

        tools._ensure_bootstrapped()
        p = _resolve_wiki_project(project)
        if p is None:
            raise HTTPException(status_code=404, detail="wiki project not found")
        pages = wiki_storage.list_pages(p.id, page_type=page_type, limit=limit)
        return {"project": p.to_dict(), "count": len(pages), "pages": [pg.to_dict() for pg in pages]}

    @app.get("/api/wiki/page")
    def api_wiki_page(
        page: str = Query(..., min_length=1, max_length=500),
        project: str | None = Query(default=None, max_length=200),
    ) -> dict:
        from hippocampus.wiki import storage as wiki_storage

        tools._ensure_bootstrapped()
        p = _resolve_wiki_project(project)
        if p is None:
            raise HTTPException(status_code=404, detail="wiki project not found")
        pg = wiki_storage.resolve_page(p.id, page)
        if pg is None:
            raise HTTPException(status_code=404, detail="wiki page not found")
        source_records = [s.to_dict() for s in wiki_storage.sources_by_ids(p.id, pg.sources)]
        return {"project": p.to_dict(), "page": pg.to_dict(), "source_records": source_records}

    @app.post("/api/wiki/query")
    def api_wiki_query(body: WikiQueryBody = Body(...)) -> dict:
        tools._ensure_bootstrapped()
        p = _resolve_wiki_project(body.project) if body.project else None
        proj_key = p.project_key if p is not None else body.project
        return tools.wiki_query(body.question, project=proj_key, limit=body.limit)

    @app.get("/api/wiki/lint")
    def api_wiki_lint(project: str | None = Query(default=None, max_length=200)) -> dict:
        tools._ensure_bootstrapped()
        p = _resolve_wiki_project(project) if project else None
        proj_key = p.project_key if p is not None else project
        return tools.wiki_lint(project=proj_key)

    # ------------------------------------------------------------------
    # A2A console
    # ------------------------------------------------------------------

    @app.get("/api/a2a/status")
    def api_a2a_status() -> dict:
        from hippocampus import a2a
        from hippocampus.a2a import client as a2a_client, policy as a2a_policy, store as a2a_store

        db = a2a_store.db_path()
        with a2a_store.connect_ro(db) as conn:
            paused = a2a_store._is_paused(conn)
        agents: list[dict[str, Any]] = []
        try:
            res = a2a_client.Mailbox().agents()
            if isinstance(res, dict) and isinstance(res.get("agents"), list):
                agents = res["agents"]
        except Exception:
            agents = []
        return {
            "enabled": a2a.enabled(),
            "paused": paused,
            "quarantine": a2a_store.quarantine_list(db),
            "policy": a2a_policy.table(),
            "audit": a2a_store.audit(db, limit=30),
            "agents": agents,
        }

    @app.post("/api/a2a/quarantine/{qid}/approve")
    def api_a2a_quarantine_approve(qid: str) -> dict:
        from hippocampus.a2a import store as a2a_store

        db = a2a_store.db_path()
        row = a2a_store.quarantine_get(db, qid)
        if row is None:
            raise HTTPException(status_code=404, detail=f"no quarantined item {qid}")
        try:
            out = tools.remember(**row["args"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not out.get("stored"):
            raise HTTPException(status_code=400, detail=f"not stored ({out.get('reason')})")
        a2a_store.quarantine_resolve(db, qid, "quarantine_approve", out["fragment"]["id"])
        return {"approved": True, "qid": qid, **out}

    @app.post("/api/a2a/quarantine/{qid}/reject")
    def api_a2a_quarantine_reject(qid: str) -> dict:
        from hippocampus.a2a import store as a2a_store

        db = a2a_store.db_path()
        if not a2a_store.quarantine_resolve(db, qid, "quarantine_reject"):
            raise HTTPException(status_code=404, detail=f"no quarantined item {qid}")
        return {"rejected": True, "qid": qid}

    @app.post("/api/a2a/pause")
    def api_a2a_pause() -> dict:
        return _a2a_set_paused(True)

    @app.post("/api/a2a/resume")
    def api_a2a_resume() -> dict:
        return _a2a_set_paused(False)

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------

    @app.get("/api/embeddings/stats")
    def api_embed_stats() -> dict:
        from hippocampus.embeddings import search as semantic_search

        return semantic_search.stats()

    @app.post("/api/embeddings/reindex")
    def api_embed_reindex(body: ReindexBody = Body(default_factory=ReindexBody)) -> dict:
        from hippocampus.embeddings import search as semantic_search

        return semantic_search.reindex(force=body.force, batch=body.batch)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @app.get("/api/config")
    def api_config_get() -> dict:
        return {
            "path": str(config.config_path()),
            "settings": config.redacted(config.all_settings()),
            "restricted_keys": sorted(_RESTRICTED_CONFIG_KEYS),
        }

    @app.post("/api/config")
    def api_config_set(body: ConfigBody = Body(...)) -> dict:
        if body.key not in config._DEFAULTS:
            raise HTTPException(status_code=422, detail="unknown setting")
        if body.key in _RESTRICTED_CONFIG_KEYS:
            raise HTTPException(status_code=403, detail="setting cannot be modified via web UI")
        try:
            config.set_setting(body.key, body.value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return api_config_get()

    # ------------------------------------------------------------------
    # Feedback log + associations
    # ------------------------------------------------------------------

    @app.get("/api/feedback")
    def api_feedback(limit: int = Query(default=50, ge=1, le=500)) -> dict:
        return {"events": feedback_store.recent(limit=limit)}

    @app.get("/api/graph")
    def api_graph(
        min_weight: float = Query(default=5.0, ge=0.0),
        tag: str | None = Query(default=None, max_length=100),
        source_type: str | None = Query(default=None, max_length=100),
        min_confidence: float = Query(default=0.0, ge=0.0, le=1.0),
        pinned_only: bool = False,
        created_after: date | None = None,
        created_before: date | None = None,
    ) -> dict:
        from hippocampus.storage import associations

        return associations.get_graph(
            min_weight=min_weight,
            tag=tag,
            source_type=source_type,
            min_confidence=min_confidence,
            pinned_only=pinned_only,
            created_after=created_after.isoformat() if created_after else None,
            created_before=created_before.isoformat() if created_before else None,
        )

    @app.get("/api/associations/{fragment_id}")
    def api_associations(fragment_id: str) -> dict:
        from hippocampus.storage import associations

        rows = associations.get_associated(fragment_id, limit=50)
        return {
            "fragment_id": fragment_id,
            "associations": [
                {"other": other, "weight": weight, "co_accessed_count": count}
                for other, weight, count in rows
            ],
        }

    # ------------------------------------------------------------------
    # Static SPA
    # ------------------------------------------------------------------

    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

        @app.get("/")
        def root() -> Response:
            index = static_dir / "index.html"
            return FileResponse(index)

    return app


def run(
    host: str = "127.0.0.1",
    port: int = 7878,
    open_browser: bool = True,
) -> None:
    if not FASTAPI_AVAILABLE:
        raise RuntimeError(
            "FastAPI is not installed. Run `uv pip install -e '.[web]'`."
        )
    if not _is_loopback_host(host):
        raise ValueError("Hippocampus web UI only binds to loopback addresses")
    tools._ensure_bootstrapped()

    app = create_app(allowed_hosts=(host,))
    log.info("serving Hippocampus web UI on http://%s:%d  (token=%s...)", host, port, CSRF_TOKEN[:8])
    if open_browser:
        webbrowser.open(f"http://{host}:{port}/")
    uvicorn.run(app, host=host, port=port, log_level="info")
