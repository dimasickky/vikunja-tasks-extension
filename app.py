"""tasks · ChatExtension + thin HTTP client to the backend service.

v3.0.0 — SDK 4.0.1 federal contract. ctx.http replaces the module-level
httpx.AsyncClient singleton; all api_*(ctx, ...) helpers are ctx-scoped
and per-request clean.
"""
import logging
import os

from pydantic import BaseModel

from imperal_sdk import Extension
from imperal_sdk.chat import ChatExtension, ActionResult  # noqa: F401 — re-exported


class NoParams(BaseModel):
    """Empty Pydantic params model for no-arg @chat.function handlers (V17 compliance)."""
    pass

log = logging.getLogger("tasks")


# ─── Config ───────────────────────────────────────────────────────────────── #

def _bridge_url() -> str:
    url = os.getenv("VIKUNJA_BRIDGE_URL", "")
    if not url:
        raise RuntimeError("VIKUNJA_BRIDGE_URL env var not set")
    return url.rstrip("/")


async def _bridge_key(ctx) -> str:
    # App-scope secret from Vault (Developer Portal → Secrets). No value in code.
    return (await ctx.secrets.get("vikunja_bridge_key")) or ""


async def _auth_headers(ctx) -> dict:
    key = await _bridge_key(ctx)
    return {"x-api-key": key} if key else {}


# ─── Identity helpers ─────────────────────────────────────────────────────── #

def imperal_id_of(ctx) -> str:
    if hasattr(ctx, "user") and ctx.user:
        return ctx.user.imperal_id
    return ""


def require_imperal_id(ctx) -> str:
    iid = imperal_id_of(ctx)
    if not iid:
        raise RuntimeError(
            "No authenticated user on context. Refusing to call the backend service "
            "with an empty imperal_id."
        )
    return iid


# ─── Bridge API helpers (ctx-scoped, per-request, no shared state) ────────── #

def _extract_error(resp) -> dict:
    """Normalise non-2xx SDK HTTPResponse from bridge."""
    body = resp.body
    code = None
    if isinstance(body, dict):
        detail = body.get("detail", str(body))
        if isinstance(detail, dict):
            # Bridge wraps its own "no working Vikunja connection" 412s as
            # {"code": "no_connection", "message": ...}; a passthrough of
            # Vikunja's own error (e.g. 412 "cannot remove last bucket of
            # view") is also a dict but never carries that sentinel — only
            # trust our own code, never leak Vikunja's own error shape here.
            if detail.get("code") == "no_connection":
                code = "no_connection"
            detail = detail.get("message") or detail.get("detail") or detail.get("error") or str(detail)
    elif isinstance(body, str):
        detail = body or f"HTTP {resp.status_code}"
    else:
        detail = f"HTTP {resp.status_code}"
    return {"status": "error", "detail": detail, "http_status": resp.status_code, "code": code}


async def api_post(ctx, path: str, data: dict) -> dict:
    r = await ctx.http.post(f"{_bridge_url()}{path}", json=data, headers=await _auth_headers(ctx))
    if not r.ok:
        return _extract_error(r)
    body = r.body
    return body if isinstance(body, dict) else {}


async def api_get(ctx, path: str, params: dict | None = None) -> dict | list:
    r = await ctx.http.get(f"{_bridge_url()}{path}", params=params or {}, headers=await _auth_headers(ctx))
    if not r.ok:
        return _extract_error(r)
    body = r.body
    return body if (isinstance(body, dict) or isinstance(body, list)) else {}


async def api_delete(ctx, path: str, params: dict | None = None) -> dict:
    r = await ctx.http.delete(f"{_bridge_url()}{path}", params=params or {}, headers=await _auth_headers(ctx))
    if not r.ok:
        return _extract_error(r)
    body = r.body
    return body if isinstance(body, dict) else {}


async def api_upload(ctx, path: str, params: dict, filename: str, data: bytes, content_type: str) -> dict:
    """PUT with multipart file(s) — used by attachment upload only.

    Vikunja's own PUT /tasks/{id}/attachments field name is `files` (plural,
    repeatable) — matches the bridge's routes_attachments.py which forwards
    the same field name straight through via call_as_user_multipart.
    """
    r = await ctx.http.put(
        f"{_bridge_url()}{path}",
        params=params,
        headers=await _auth_headers(ctx),
        files={"files": (filename, data, content_type)},
    )
    if not r.ok:
        return _extract_error(r)
    body = r.body
    return body if isinstance(body, dict) else {}


async def api_get_raw(ctx, path: str, params: dict | None = None) -> dict:
    """GET raw/text file response from bridge (used for attachment downloads).

    Returns {"status": "ok", "body": ..., "content_type": ..., "filename": ...}
    on 2xx, or the standard _extract_error(r) dict on failure. Preserves raw
    bytes/str/parsed JSON body so handlers can handle text, JSON, and binary
    payloads cleanly across imperal-sdk versions.
    """
    r = await ctx.http.get(f"{_bridge_url()}{path}", params=params or {}, headers=await _auth_headers(ctx))
    if not r.ok:
        return _extract_error(r)

    raw_headers = getattr(r, "headers", None) or {}
    headers_lower = {str(k).lower(): str(v) for k, v in raw_headers.items()}
    content_type = headers_lower.get("content-type", "application/octet-stream")
    disposition = headers_lower.get("content-disposition", "")
    filename = ""
    if "filename=" in disposition:
        filename = disposition.split("filename=", 1)[1].strip().strip('"; ')

    return {
        "status": "ok",
        "body": r.body,
        "content_type": content_type,
        "filename": filename,
    }


def is_no_connection_error(resp: dict) -> bool:
    """True only for the bridge's own "no working Vikunja connection" signal.

    NOT a bare `http_status == 412` check: Vikunja itself uses 412 for
    generic precondition failures too (e.g. "cannot remove the last bucket
    of a view"), which must surface as the real error, not get relabeled
    "no Vikunja connected".
    """
    return isinstance(resp, dict) and resp.get("code") == "no_connection"


def bridge_error_result(resp: dict, default_prefix: str, default_code: str = "TASKS_BRIDGE_ERROR") -> ActionResult:
    """Create a structured ActionResult error from a bridge response.

    Maps missing Vikunja connections and HTTP 401/403 auth failures to SDK 6.18.1
    HUMAN_ACTION_ERROR_CODES (AUTH_EXPIRED / PERMISSION_DENIED) with structured
    needs_human payloads so autonomous agents can request reconnection cleanly.
    """
    try:
        from imperal_sdk.chat.error_codes import AUTH_EXPIRED, PERMISSION_DENIED
    except ImportError:
        AUTH_EXPIRED = "AUTH_EXPIRED"
        PERMISSION_DENIED = "PERMISSION_DENIED"

    if is_no_connection_error(resp):
        return ActionResult.error(
            "No Vikunja connected. Connect your Vikunja in the tasks panel first.",
            code=AUTH_EXPIRED,
            needs_human={
                "what": "Connect your Vikunja instance in the tasks panel",
                "kind": "means",
            },
        )

    http_status = resp.get("http_status") if isinstance(resp, dict) else None
    detail = resp.get("detail") or resp.get("error") or resp.get("message")
    if isinstance(detail, dict):
        detail = detail.get("detail") or detail.get("error") or detail.get("message") or str(detail)
    msg = f"{default_prefix}: {detail}" if detail else default_prefix

    if http_status == 401:
        return ActionResult.error(
            msg,
            code=AUTH_EXPIRED,
            needs_human={
                "what": "Reconnect your Vikunja account in the tasks panel (token expired or revoked)",
                "kind": "means",
            },
        )
    if http_status == 403:
        return ActionResult.error(
            msg,
            code=PERMISSION_DENIED,
            needs_human={
                "what": "Verify Vikunja account permissions for this project or task",
                "kind": "means",
            },
        )

    return ActionResult.error(msg, code=default_code)


async def resolve_project_id(ctx, imperal_id: str, project_name: str) -> int | None:
    """Case-insensitive project name → project_id. exact → startswith → contains."""
    resp = await api_get(ctx, "/v1/projects", {"imperal_id": imperal_id})
    projects = resp if isinstance(resp, list) else []
    name_lower = project_name.strip().lower()
    for proj in projects:
        if (proj.get("title") or "").lower() == name_lower:
            return proj["id"]
    for proj in projects:
        if (proj.get("title") or "").lower().startswith(name_lower):
            return proj["id"]
    for proj in projects:
        if name_lower in (proj.get("title") or "").lower():
            return proj["id"]
    return None


# ─── Extension ───────────────────────────────────────────────────────────── #

ext = Extension(
    "tasks",
    version="3.50.0",
    capabilities=["tasks:read", "tasks:write"],
    display_name="Vikunja Tasks Connector",
    description=(
        "Kanban task manager connecting to your own Vikunja instance — "
        "create, assign, filter tasks and manage projects and labels."
    ),
    icon="icon.svg",
    actions_explicit=True,
)


# ─── Semantic Omnisearch Provider (SDK 5.15+) ─────────────────────────────── #

from imperal_sdk.search import SearchEntityResult


@ext.search_provider("tasks", description="Search personal Vikunja tasks by title or project")
async def search_provider_tasks(ctx, query: str) -> list[SearchEntityResult]:
    """Provide search results for global Cmd+K omnisearch."""
    imperal_id = imperal_id_of(ctx)
    if not imperal_id or not query or not query.strip():
        return []
    try:
        resp = await api_get(ctx, "/v1/tasks/all", {
            "imperal_id": imperal_id,
            "s": query.strip(),
            "per_page": 10,
        })
        tasks = resp if isinstance(resp, list) else []
        results = []
        for t in tasks:
            tid = str(t.get("id", ""))
            title = t.get("title", "Untitled")
            desc = t.get("description", "")
            snippet = desc[:120] if desc else (f"Priority: {t.get('priority', 0)} · Done: {t.get('done', False)}")
            results.append(SearchEntityResult(
                id=tid,
                title=title,
                type="task",
                snippet=snippet,
                url=f"/workspace/tasks?task_id={tid}",
                metadata={
                    "project_id": t.get("project_id"),
                    "bucket_id": t.get("bucket_id"),
                    "done": t.get("done", False),
                },
            ))
        return results
    except Exception as exc:
        log.warning("search_provider_tasks failed: %s", exc)
        return []


chat = ChatExtension(
    ext=ext,
    tool_name="tool_tasks_chat",
    description=(
        "Tasks manager — kanban boards, projects, due dates, labels, "
        "assignees, comments. Each user connects their own Vikunja "
        "instance; data lives in the user's Vikunja, never on our side."
    ),
)


# ─── Secrets (app-scope: one developer-owned key, shared by all users) ────── #

ext.secret(
    name="vikunja_bridge_key",
    description=(
        "API key the tasks backend (Vikunja bridge) authenticates with. "
        "Shared across all users; set once in Developer Portal → Secrets."
    ),
    scope="app",
    required=True,
    max_bytes=256,
)(lambda: None)


# ─── Lifecycle ────────────────────────────────────────────────────────────── #

@ext.health_check
async def health(ctx) -> dict:
    try:
        r = await ctx.http.get(f"{_bridge_url()}/health", headers=await _auth_headers(ctx))
        if not r.ok:
            return {"status": "degraded", "version": ext.version, "bridge": "unreachable"}
        body = r.body if isinstance(r.body, dict) else {}
        return {"status": "ok", "version": ext.version, "bridge": body.get("status")}
    except Exception:
        return {"status": "degraded", "version": ext.version, "bridge": "unreachable"}


# ─── Pagination helper ────────────────────────────────────────────────────── #

_MAX_PAGES = 20  # 20 * 50 = 1000 tasks max


async def fetch_all_pages(ctx, base_params: dict) -> list:
    """Paginate /v1/tasks/all until exhausted or _MAX_PAGES reached."""
    all_tasks: list = []
    for page in range(1, _MAX_PAGES + 1):
        q = {**base_params, "page": page, "per_page": 50}
        resp = await api_get(ctx, "/v1/tasks/all", q)
        if isinstance(resp, dict):
            break
        if not isinstance(resp, list) or len(resp) == 0:
            break
        all_tasks.extend(resp)
        if len(resp) < 50:
            break
    return all_tasks
