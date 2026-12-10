"""tasks · Task attachment handlers (upload / list / read / delete).

Vikunja itself stores the files (task_attachments_enabled=true, 20MB cap per
/api/v1/info) — these handlers are a thin pass-through to the bridge's
routes_attachments.py, which streams bytes straight to the user's own
Vikunja instance. No file bytes are ever persisted by this extension or by
vikunja-bridge.

Supports both:
  1. Imperal Panel UI (`ui.FileUpload` payload via `files=[{name, data_base64, content_type}]`)
  2. Autonomous agents / chat (`filename` + `content` for UTF-8 text/Markdown/JSON/code,
     or `filename` + `content_base64` for arbitrary bytes)
  3. Reading task attachments (`read_task_attachment` by `attachment_id` or `filename`,
     with character pagination for large text files and a panel preview/download view).
"""

import asyncio
import base64
import json
import logging
import mimetypes
import os
import urllib.parse
from typing import List, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from imperal_sdk import ui
from imperal_sdk.chat import ActionResult
from imperal_sdk.chat.error_codes import VALIDATION_MISSING_FIELD

from app import api_get, api_get_raw, api_delete, api_upload, chat
from handlers_crud import _require_user, _bridge_error_msg, _check_batch_size, _BULK_CONCURRENCY
from models_return import (
    UploadTaskAttachmentResult,
    ListTaskAttachmentsResult,
    ReadTaskAttachmentResult,
    DeleteTaskAttachmentResult,
    DeleteTaskAttachmentsResult,
)
from error_codes import TASKS_BRIDGE_ERROR, TASKS_ATTACHMENT_NOT_FOUND, TASKS_ATTACHMENT_TOO_LARGE

log = logging.getLogger("tasks")

_MODEL_CONFIG = ConfigDict(populate_by_name=True)

_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # Vikunja default cap (20MB)
_DEFAULT_READ_LIMIT = 32_000
_MAX_READ_LIMIT = 100_000
_MAX_INLINE_B64_BYTES = 256 * 1024
_MAX_DATA_URI_CHARS = 100_000

_EXTRA_MIME_BY_EXT: dict[str, str] = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".toml": "application/toml",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".conf": "text/plain",
    ".env": "text/plain",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".jsx": "text/javascript",
    ".sh": "text/x-shellscript",
    ".bash": "text/x-shellscript",
    ".sql": "application/sql",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".xml": "application/xml",
    ".svg": "image/svg+xml",
    ".diff": "text/x-diff",
    ".patch": "text/x-diff",
    ".go": "text/plain",
    ".rs": "text/plain",
    ".java": "text/plain",
    ".c": "text/plain",
    ".h": "text/plain",
    ".cpp": "text/plain",
    ".rb": "text/plain",
    ".php": "text/plain",
}

_BINARY_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff", ".heic",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp",
    ".mp3", ".wav", ".ogg", ".flac", ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".wasm", ".pyc", ".woff", ".woff2", ".ttf", ".otf",
})

_TEXT_EXTENSIONS = frozenset(_EXTRA_MIME_BY_EXT.keys())

_CODE_LANG_BY_EXT: dict[str, str] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".sh": "bash",
    ".bash": "bash",
    ".sql": "sql",
    ".html": "html",
    ".css": "css",
    ".xml": "xml",
    ".diff": "diff",
    ".patch": "diff",
    ".go": "go",
    ".rs": "rust",
}


def _sanitize_filename(name: str, default: str = "attachment.txt") -> str:
    cleaned = os.path.basename((name or "").strip().replace("\\", "/"))
    return cleaned or default


def _guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    ext = os.path.splitext((filename or "").lower())[1]
    if ext in _EXTRA_MIME_BY_EXT:
        return _EXTRA_MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(filename or "")
    return guessed or fallback


def _is_known_binary(filename: str, content_type: str) -> bool:
    ext = os.path.splitext((filename or "").lower())[1]
    if ext in _BINARY_EXTENSIONS:
        return True
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct == "image/svg+xml":
        return False
    if ct.startswith(("image/", "audio/", "video/", "font/")):
        return True
    if ct in (
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/msword",
    ) or ct.startswith("application/vnd."):
        return True
    return False


def _strip_data_uri(b64: str) -> str:
    if b64.startswith("data:") and "," in b64:
        return b64.split(",", 1)[1]
    return b64


def _extract_files(
    payload,
    filename: Optional[str] = None,
    content: Optional[str] = None,
    content_base64: Optional[str] = None,
    content_type: Optional[str] = None,
) -> list[tuple[bytes | None, str, str, Optional[str]]]:
    """Return [(raw_bytes_or_None, filename, content_type, decode_error), ...].

    Supports:
      - Panel `ui.FileUpload(multiple=True)` payload: list[dict] or single dict with
        `data_base64` (or `content_base64` / `content` / `text`), `name`/`filename`, `content_type`.
      - Direct agent parameters: `filename` + `content` (UTF-8 text) or `content_base64`.
    """
    out: list[tuple[bytes | None, str, str, Optional[str]]] = []

    if isinstance(payload, dict):
        items = [payload]
    elif isinstance(payload, list):
        items = [p for p in payload if isinstance(p, dict)]
    else:
        items = []

    for item in items:
        fname = _sanitize_filename(item.get("name") or item.get("filename") or "file", default="file")
        b64 = item.get("data_base64") or item.get("content_base64") or ""
        text_val = item.get("content") if item.get("content") is not None else item.get("text")
        if b64:
            ct = item.get("content_type") or _guess_mime(fname, "application/octet-stream")
            try:
                raw = base64.b64decode(_strip_data_uri(str(b64)), validate=False)
                out.append((raw, fname, ct, None))
            except Exception:
                out.append((None, fname, ct, "invalid base64"))
        elif text_val is not None:
            ct = item.get("content_type") or _guess_mime(fname, "text/plain; charset=utf-8")
            out.append((str(text_val).encode("utf-8"), fname, ct, None))

    # Direct agent upload params (when files payload is omitted or combined)
    if content_base64 is not None or content is not None:
        default_name = "attachment.bin" if content_base64 is not None else "attachment.txt"
        fname = _sanitize_filename(filename or default_name, default=default_name)
        if content_base64 is not None:
            ct = content_type or _guess_mime(fname, "application/octet-stream")
            try:
                raw = base64.b64decode(_strip_data_uri(content_base64), validate=False)
                out.append((raw, fname, ct, None))
            except Exception:
                out.append((None, fname, ct, "invalid base64"))
        elif content is not None:
            ct = content_type or _guess_mime(fname, "text/plain; charset=utf-8")
            out.append((content.encode("utf-8"), fname, ct, None))

    return out


class UploadTaskAttachmentParams(BaseModel):
    model_config = _MODEL_CONFIG

    task_id: int = Field(..., description="Integer task ID. Never UUID.")
    files: object = Field(
        default=None,
        description=(
            "Panel FileUpload payload (list[dict] with data_base64/name/content_type). "
            "Agents can omit this and pass filename + content (UTF-8 text) or content_base64 directly."
        ),
        validation_alias=AliasChoices("files", "file", "upload"),
    )
    filename: Optional[str] = Field(
        default=None,
        description="Filename when attaching directly from chat/agent (e.g. 'handoff.md', 'patch.diff', 'spec.json').",
        validation_alias=AliasChoices("filename", "name", "file_name"),
    )
    content: Optional[str] = Field(
        default=None,
        description="UTF-8 text content of the file (Markdown, code, JSON, YAML, diff, logs) to attach directly.",
        validation_alias=AliasChoices("content", "text", "body"),
    )
    content_base64: Optional[str] = Field(
        default=None,
        description="Base64-encoded file bytes (optional alternative to 'content' for binary files).",
        validation_alias=AliasChoices("content_base64", "data_base64", "base64"),
    )
    content_type: Optional[str] = Field(
        default=None,
        description="Optional MIME type (auto-detected from filename when omitted).",
        validation_alias=AliasChoices("content_type", "mime_type", "mime"),
    )


class ListTaskAttachmentsParams(BaseModel):
    task_id: int = Field(..., description="Integer task ID. Never UUID.")


class ReadTaskAttachmentParams(BaseModel):
    model_config = _MODEL_CONFIG

    task_id: int = Field(..., description="Integer task ID. Never UUID.")
    attachment_id: Optional[int] = Field(
        default=None,
        description="Integer attachment ID from list_task_attachments or get_task. Optional if filename is given.",
        validation_alias=AliasChoices("attachment_id", "id", "att_id"),
    )
    filename: Optional[str] = Field(
        default=None,
        description="Attachment filename to look up and read (e.g. 'handoff.md'). Uses the newest match if duplicated.",
        validation_alias=AliasChoices("filename", "name", "file_name"),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="Character offset to start reading from (for paginating large text files).",
    )
    limit: int = Field(
        default=_DEFAULT_READ_LIMIT,
        ge=1,
        le=_MAX_READ_LIMIT,
        description=f"Maximum characters to return per call (default {_DEFAULT_READ_LIMIT}, max {_MAX_READ_LIMIT}).",
    )

    @field_validator("attachment_id", mode="before")
    @classmethod
    def _coerce_attachment_id(cls, v):
        if v is None or v == "":
            return None
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("attachment_"):
                s = s[len("attachment_"):]
            try:
                return int(s)
            except ValueError:
                return v
        return v


class DeleteTaskAttachmentParams(BaseModel):
    task_id: int = Field(..., description="Integer task ID. Never UUID.")
    attachment_id: int = Field(..., description="Integer attachment ID from list_task_attachments.")


def _attachment_item(raw: dict, fallback_task_id: Optional[int] = None) -> dict:
    """Normalise either a raw Vikunja attachment dict ({id, task_id, file: {name, size, mime}})
    or an already-normalised AttachmentItem dict ({attachment_id, task_id, filename, size, mime})."""
    file_info = raw.get("file") if isinstance(raw.get("file"), dict) else {}
    att_id = raw.get("attachment_id") if raw.get("attachment_id") is not None else raw.get("id")
    task_id = raw.get("task_id") if raw.get("task_id") is not None else fallback_task_id
    filename = raw.get("filename") or file_info.get("name") or ""
    size = raw.get("size") if raw.get("size") is not None else file_info.get("size")
    mime = raw.get("mime") or file_info.get("mime") or None
    return {
        "attachment_id": att_id,
        "task_id": task_id,
        "filename": filename,
        "size": size,
        "mime": mime,
        "created": raw.get("created"),
    }


def _resolve_attachment_meta(
    items: list[dict],
    attachment_id: Optional[int],
    filename: Optional[str],
) -> Optional[dict]:
    """Find attachment metadata by attachment_id or filename (newest match wins on duplicate names)."""
    if attachment_id is not None:
        for item in items:
            if item.get("attachment_id") == attachment_id:
                return item
        return None

    target = (filename or "").strip()
    if not target:
        return None

    def _sort_key(item: dict) -> int:
        aid = item.get("attachment_id")
        return int(aid) if isinstance(aid, int) else 0

    exact = [a for a in items if (a.get("filename") or "") == target]
    if exact:
        return max(exact, key=_sort_key)

    lower = target.lower()
    ci = [a for a in items if (a.get("filename") or "").lower() == lower]
    if ci:
        return max(ci, key=_sort_key)

    base = os.path.basename(lower)
    by_base = [a for a in items if os.path.basename((a.get("filename") or "").lower()) == base]
    if by_base:
        return max(by_base, key=_sort_key)

    return None


@chat.function(
    "upload_task_attachment",
    action_type="write",
    chain_callable=True,
    id_projection="task_id",
    effects=["update:task"],
    event="task.attachment_uploaded",
    description=(
        "Attach a file (Markdown spec, code, JSON, diff, log, photo, PDF) to a task. "
        "Vikunja stores the file itself (max 20MB). Agents can pass task_id + filename + "
        "content (UTF-8 text) or content_base64 directly without needing the panel UI; "
        "panel FileUpload payloads via 'files' are also supported."
    ),
    data_model=UploadTaskAttachmentResult,
)
async def upload_task_attachment(ctx, params: UploadTaskAttachmentParams) -> ActionResult:
    """Upload one or more file attachments to a task (from agent text/base64 or panel FileUpload)."""
    imperal_id = _require_user(ctx)
    if isinstance(imperal_id, ActionResult):
        return imperal_id

    files = _extract_files(
        params.files,
        filename=params.filename,
        content=params.content,
        content_base64=params.content_base64,
        content_type=params.content_type,
    )
    if not files:
        return ActionResult.error(
            "No file provided. Pass filename + content (or content_base64), or attach a file from the panel.",
            code=VALIDATION_MISSING_FIELD,
        )

    uploaded: list[dict] = []
    failed: list[str] = []
    oversized_only = True

    for data, filename, content_type, decode_err in files:
        if decode_err or data is None:
            oversized_only = False
            failed.append(f"{filename} ({decode_err or 'empty payload'})")
            continue

        if len(data) > _MAX_ATTACHMENT_BYTES:
            failed.append(f"{filename} (over Vikunja's 20MB limit)")
            continue

        resp = await api_upload(
            ctx,
            f"/v1/tasks/{params.task_id}/attachments",
            {"imperal_id": imperal_id},
            filename,
            data,
            content_type,
        )
        if isinstance(resp, dict) and resp.get("status") == "error":
            if resp.get("http_status") != 413:
                oversized_only = False
            failed.append(f"{filename} ({_bridge_error_msg(resp, 'upload failed')})")
            continue

        # Vikunja's own response shape is {"success": [TaskAttachment...], "errors": [...]}
        # (pkg/routes/api/v1/task_attachment.go) — NOT a flat attachment list.
        raw_success = resp.get("success") if isinstance(resp, dict) else None
        raw_errors = resp.get("errors") if isinstance(resp, dict) else None
        item_uploaded = [_attachment_item(a, fallback_task_id=params.task_id) for a in (raw_success or [])]

        if not item_uploaded:
            oversized_only = False
            detail = f" ({raw_errors[0].get('message', '')})" if raw_errors else ""
            failed.append(f"{filename}{detail}")
            continue

        uploaded.extend(item_uploaded)

    if not uploaded:
        err_code = TASKS_ATTACHMENT_TOO_LARGE if oversized_only else TASKS_BRIDGE_ERROR
        return ActionResult.error(
            f"Vikunja rejected all {len(files)} file(s): {'; '.join(failed)}.",
            code=err_code,
        )

    if failed:
        summary = (
            f"Uploaded {len(uploaded)} of {len(files)} file(s) to task #{params.task_id} "
            f"— {len(failed)} failed: {'; '.join(failed)}"
        )
    else:
        names = ", ".join(f"{a['filename']} (ID: {a['attachment_id']})" for a in uploaded)
        summary = f"Uploaded {names} to task #{params.task_id}."

    return ActionResult.success(
        summary=summary,
        data={"task_id": params.task_id, "uploaded": uploaded, "refresh_panels": ["sidebar", "editor"]},
    )


@chat.function(
    "list_task_attachments",
    action_type="read",
    chain_callable=True,
    effects=[],
    description="List all attachments (files/photos) on a task with their integer attachment_id, filename, size, and MIME type.",
    data_model=ListTaskAttachmentsResult,
)
async def list_task_attachments(ctx, params: ListTaskAttachmentsParams) -> ActionResult:
    """List attachments on a task."""
    imperal_id = _require_user(ctx)
    if isinstance(imperal_id, ActionResult):
        return imperal_id

    resp = await api_get(ctx, f"/v1/tasks/{params.task_id}/attachments", {"imperal_id": imperal_id})
    if isinstance(resp, dict) and resp.get("status") == "error":
        return ActionResult.error(_bridge_error_msg(resp, "Couldn't list attachments"), code=TASKS_BRIDGE_ERROR)

    raw_items = resp if isinstance(resp, list) else []
    items = [_attachment_item(a, fallback_task_id=params.task_id) for a in raw_items]
    if not items:
        return ActionResult.success(
            summary=f"No attachments on task #{params.task_id}.",
            data={"task_id": params.task_id, "count": 0, "attachments": []},
        )

    lines = "\n".join(f"• {a['filename']} (ID: {a['attachment_id']})" for a in items)
    return ActionResult.success(
        summary=f"{len(items)} attachment(s) on task #{params.task_id}:\n{lines}",
        data={"task_id": params.task_id, "count": len(items), "attachments": items},
    )


@chat.function(
    "read_task_attachment",
    action_type="read",
    chain_callable=True,
    id_projection="task_id",
    effects=[],
    description=(
        "Read/download the content of a file attached to a task. Pass task_id plus either "
        "attachment_id or filename (newest match used if duplicated). Returns UTF-8 text "
        "(Markdown, code, JSON, YAML, diff, logs) with offset/limit pagination so another "
        "agent or user can read instructions and files directly from the task."
    ),
    data_model=ReadTaskAttachmentResult,
)
async def read_task_attachment(ctx, params: ReadTaskAttachmentParams) -> ActionResult:
    """Download and read a task attachment by attachment_id or filename."""
    imperal_id = _require_user(ctx)
    if isinstance(imperal_id, ActionResult):
        return imperal_id

    if params.attachment_id is None and not (params.filename and params.filename.strip()):
        return ActionResult.error(
            "Pass attachment_id or filename to read an attachment. Call list_task_attachments first to see available files.",
            code=VALIDATION_MISSING_FIELD,
        )

    # Fetch attachment list for metadata + filename resolution
    list_resp = await api_get(ctx, f"/v1/tasks/{params.task_id}/attachments", {"imperal_id": imperal_id})
    if isinstance(list_resp, dict) and list_resp.get("status") == "error":
        return ActionResult.error(_bridge_error_msg(list_resp, "Couldn't list attachments"), code=TASKS_BRIDGE_ERROR)

    raw_items = list_resp if isinstance(list_resp, list) else []
    items = [_attachment_item(a, fallback_task_id=params.task_id) for a in raw_items]
    meta = _resolve_attachment_meta(items, params.attachment_id, params.filename)

    if meta is None:
        if params.attachment_id is None:
            available = ", ".join(f"{a['filename']} (ID: {a['attachment_id']})" for a in items[:10])
            hint = f" Available: {available}." if available else " This task has no attachments."
            return ActionResult.error(
                f"Attachment '{params.filename}' not found on task #{params.task_id}.{hint}",
                code=TASKS_ATTACHMENT_NOT_FOUND,
            )
        # If attachment_id was explicitly given and list didn't include it, still verify via direct GET
        # so 404 vs bridge error is reported cleanly; fallback metadata stays minimal.
        att_id = params.attachment_id
    else:
        att_id = meta["attachment_id"]

    raw_resp = await api_get_raw(
        ctx,
        f"/v1/tasks/{params.task_id}/attachments/{att_id}",
        {"imperal_id": imperal_id},
    )
    if isinstance(raw_resp, dict) and raw_resp.get("status") == "error":
        code = TASKS_ATTACHMENT_NOT_FOUND if raw_resp.get("http_status") == 404 else TASKS_BRIDGE_ERROR
        return ActionResult.error(_bridge_error_msg(raw_resp, "Couldn't download attachment"), code=code)

    filename = (
        (meta or {}).get("filename")
        or raw_resp.get("filename")
        or params.filename
        or f"attachment_{att_id}"
    )
    resp_ct = raw_resp.get("content_type") or ""
    meta_mime = (meta or {}).get("mime") or ""
    if meta_mime and meta_mime != "application/octet-stream":
        content_type = meta_mime
    elif resp_ct and resp_ct != "application/octet-stream":
        content_type = resp_ct
    else:
        content_type = _guess_mime(filename, resp_ct or "application/octet-stream")

    size = (meta or {}).get("size")
    body = raw_resp.get("body")

    # ── Case 1: Parsed JSON from ctx.http ────────────────────────────────
    if isinstance(body, (dict, list)):
        text = json.dumps(body, ensure_ascii=False, indent=2)
        if size is None:
            size = len(text.encode("utf-8"))
        return _build_text_attachment_result(
            params.task_id, att_id, filename, content_type, size, text, params.offset, params.limit,
        )

    # ── Case 2: Raw bytes preserved ──────────────────────────────────────
    if isinstance(body, (bytes, bytearray)):
        raw_bytes = bytes(body)
        if size is None:
            size = len(raw_bytes)
        if not _is_known_binary(filename, content_type) and b"\x00" not in raw_bytes:
            try:
                text = raw_bytes.decode("utf-8")
                return _build_text_attachment_result(
                    params.task_id, att_id, filename, content_type, size, text, params.offset, params.limit,
                )
            except UnicodeDecodeError:
                pass

        if len(raw_bytes) <= _MAX_INLINE_B64_BYTES:
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return ActionResult.success(
                summary=f"Attachment '{filename}' (ID: {att_id}, {content_type}, {size} bytes) is binary — returned as base64.",
                data=ReadTaskAttachmentResult(
                    task_id=params.task_id,
                    attachment_id=att_id,
                    filename=filename,
                    content_type=content_type,
                    size=size,
                    is_text=False,
                    encoding="base64",
                    content=None,
                    content_base64=b64,
                    offset=0,
                    returned_chars=len(b64),
                    total_chars=len(b64),
                    truncated=False,
                    next_offset=None,
                ),
            )
        return ActionResult.success(
            summary=(
                f"Attachment '{filename}' (ID: {att_id}, {content_type}, {size} bytes) is a large binary file "
                f"(exceeds {_MAX_INLINE_B64_BYTES // 1024}KB inline base64 cap). Open it in Vikunja."
            ),
            data=ReadTaskAttachmentResult(
                task_id=params.task_id,
                attachment_id=att_id,
                filename=filename,
                content_type=content_type,
                size=size,
                is_text=False,
                encoding="binary",
                content=None,
                content_base64=None,
                offset=0,
                returned_chars=0,
                total_chars=None,
                truncated=True,
                next_offset=None,
            ),
        )

    # ── Case 3: String body (SDK HTTPClient._wrap decodes via resp.text) ─
    text_body = "" if body is None else str(body)
    ext = os.path.splitext(filename.lower())[1]
    looks_corrupted_binary = (
        _is_known_binary(filename, content_type)
        or "\x00" in text_body
        or ("\ufffd" in text_body and ext not in _TEXT_EXTENSIONS)
    )
    if looks_corrupted_binary:
        return ActionResult.success(
            summary=(
                f"Attachment '{filename}' (ID: {att_id}, {content_type}"
                f"{f', {size} bytes' if size is not None else ''}) is a binary file and cannot be read as UTF-8 text. "
                "For agent handoffs, attach text/Markdown/JSON/YAML/code files, or open this binary file in Vikunja."
            ),
            data=ReadTaskAttachmentResult(
                task_id=params.task_id,
                attachment_id=att_id,
                filename=filename,
                content_type=content_type,
                size=size,
                is_text=False,
                encoding="binary",
                content=None,
                content_base64=None,
                offset=0,
                returned_chars=0,
                total_chars=None,
                truncated=True,
                next_offset=None,
            ),
        )

    if size is None:
        size = len(text_body.encode("utf-8"))
    return _build_text_attachment_result(
        params.task_id, att_id, filename, content_type, size, text_body, params.offset, params.limit,
    )


def _build_text_attachment_result(
    task_id: int,
    att_id: int,
    filename: str,
    content_type: str,
    size: int,
    text: str,
    offset: int,
    limit: int,
) -> ActionResult:
    total_chars = len(text)
    chunk = text[offset : offset + limit]
    end_pos = offset + len(chunk)
    truncated = end_pos < total_chars
    next_offset = end_pos if truncated else None

    if truncated:
        summary = (
            f"Read '{filename}' (ID: {att_id}) on task #{task_id}: "
            f"chars {offset}..{end_pos} of {total_chars} (truncated; pass offset={next_offset} for next page)."
        )
    else:
        summary = f"Read '{filename}' (ID: {att_id}) on task #{task_id} ({total_chars} chars)."

    ext = os.path.splitext(filename.lower())[1]
    lang = _CODE_LANG_BY_EXT.get(ext, "text")

    panel_children: list = []
    if len(chunk) <= _MAX_DATA_URI_CHARS and offset == 0 and not truncated:
        mime_base = content_type.split(";", 1)[0].strip() or "text/plain"
        data_uri = f"data:{mime_base};charset=utf-8," + urllib.parse.quote(chunk)
        panel_children.append(
            ui.Button(
                f"Download {filename[:40]}",
                icon="Download",
                variant="primary",
                on_click=ui.Open(data_uri),
            )
        )
    panel_children.append(ui.Code(chunk, language=lang))

    return ActionResult.success(
        summary=summary,
        data=ReadTaskAttachmentResult(
            task_id=task_id,
            attachment_id=att_id,
            filename=filename,
            content_type=content_type,
            size=size,
            is_text=True,
            encoding="utf-8",
            content=chunk,
            content_base64=None,
            offset=offset,
            returned_chars=len(chunk),
            total_chars=total_chars,
            truncated=truncated,
            next_offset=next_offset,
        ),
        ui=ui.Stack(panel_children, direction="v", gap=2),
    )


@chat.function(
    "delete_task_attachment",
    action_type="destructive",
    chain_callable=True,
    id_projection="task_id",
    effects=["update:task"],
    event="task.attachment_deleted",
    description="Remove a file attachment from a task. Cannot be undone.",
    data_model=DeleteTaskAttachmentResult,
)
async def delete_task_attachment(ctx, params: DeleteTaskAttachmentParams) -> ActionResult:
    """Delete an attachment from a task."""
    imperal_id = _require_user(ctx)
    if isinstance(imperal_id, ActionResult):
        return imperal_id

    resp = await api_delete(
        ctx,
        f"/v1/tasks/{params.task_id}/attachments/{params.attachment_id}",
        params={"imperal_id": imperal_id},
    )
    if isinstance(resp, dict) and resp.get("status") == "error":
        code = TASKS_ATTACHMENT_NOT_FOUND if resp.get("http_status") == 404 else TASKS_BRIDGE_ERROR
        return ActionResult.error(_bridge_error_msg(resp, "Couldn't delete attachment"), code=code)

    return ActionResult.success(
        summary=f"Deleted attachment #{params.attachment_id} from task #{params.task_id}.",
        data={
            "task_id": params.task_id,
            "attachment_id": params.attachment_id,
            "deleted": True,
            "refresh_panels": ["sidebar", "editor"],
        },
    )


class DeleteTaskAttachmentsParams(BaseModel):
    model_config = _MODEL_CONFIG

    task_id: int = Field(..., description="Integer task ID. Never UUID.")
    attachment_ids: List[int] = Field(
        ...,
        description="List of integer attachment IDs to delete — from list_task_attachments.",
        validation_alias=AliasChoices("attachment_ids", "ids", "message_ids"),
    )

    @field_validator("attachment_ids", mode="before")
    @classmethod
    def _coerce_attachment_ids(cls, v):
        if not isinstance(v, list):
            return v
        cleaned = []
        for item in v:
            if isinstance(item, str):
                s = item.strip()
                if s.startswith("attachment_"):
                    s = s[len("attachment_"):]
                try:
                    cleaned.append(int(s))
                except ValueError:
                    cleaned.append(item)
            else:
                cleaned.append(item)
        return cleaned


@chat.function(
    "delete_task_attachments",
    action_type="destructive",
    chain_callable=True,
    id_projection="task_id",
    effects=["update:task"],
    event="task.attachments_deleted",
    description=(
        "Remove SEVERAL file attachments from a task at once. Pass task_id and "
        "attachment_ids (list of integers from list_task_attachments). Use when the user "
        "wants to remove 2+ attachments in one request. Cannot be undone."
    ),
    data_model=DeleteTaskAttachmentsResult,
)
async def delete_task_attachments(ctx, params: DeleteTaskAttachmentsParams) -> ActionResult:
    """Delete a set of attachments from one task, reported per attachment.

    Same reasoning as tasks' other bulk tools (see handlers_crud.py
    _run_task_batch): a bounded, concurrent fan-out with one row per item, so
    a partial failure among several deletes is visible rather than silently
    swallowed. There is no bulk-delete endpoint on Vikunja's own API for
    attachments, so this issues one DELETE per id.
    """
    imperal_id = _require_user(ctx)
    if isinstance(imperal_id, ActionResult):
        return imperal_id

    oversized = _check_batch_size(params.attachment_ids, "attachments")
    if oversized:
        return oversized

    sem = asyncio.Semaphore(_BULK_CONCURRENCY)

    async def _delete_one(att_id: int) -> dict:
        async with sem:
            resp = await api_delete(
                ctx,
                f"/v1/tasks/{params.task_id}/attachments/{att_id}",
                params={"imperal_id": imperal_id},
            )
        if isinstance(resp, dict) and resp.get("status") == "error":
            return {
                "attachment_id": att_id,
                "deleted": False,
                "error": _bridge_error_msg(resp, "Delete failed"),
            }
        return {"attachment_id": att_id, "deleted": True}

    results = await asyncio.gather(*(_delete_one(a) for a in params.attachment_ids))
    results = list(results)

    deleted_count = sum(1 for r in results if r["deleted"])
    failed_count = len(results) - deleted_count
    summary = f"Deleted {deleted_count} attachment(s) from task #{params.task_id}."
    if failed_count:
        summary += f" {failed_count} failed."

    return ActionResult.success(
        summary=summary,
        data={
            "task_id": params.task_id,
            "deleted_count": deleted_count,
            "failed_count": failed_count,
            "results": results,
            "refresh_panels": ["sidebar", "editor"],
        },
    )
