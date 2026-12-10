"""Tests for task attachments: agent direct upload, read_task_attachment, get_task attachments & panel rendering."""
from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import handlers_attachments as ha
import handlers_crud as hc
import panels_task
from error_codes import TASKS_ATTACHMENT_NOT_FOUND, TASKS_ATTACHMENT_TOO_LARGE
from imperal_sdk.chat.error_codes import VALIDATION_MISSING_FIELD


def _make_attachment_ctx(
    *,
    get_responses: dict | None = None,
    put_responses: list | None = None,
    delete_responses: dict | None = None,
):
    get_map = get_responses or {}
    put_queue = list(put_responses or [])
    put_calls: list[dict] = []
    get_calls: list[dict] = []
    delete_calls: list[dict] = []

    async def _fake_get(url, params=None, headers=None):
        get_calls.append({"url": url, "params": params, "headers": headers})
        for key in sorted(get_map.keys(), key=len, reverse=True):
            if url.endswith(key):
                val = get_map[key]
                if callable(val):
                    return val(url, params, headers)
                if isinstance(val, SimpleNamespace):
                    return val
                return SimpleNamespace(ok=True, status_code=200, body=val, headers={"content-type": "application/json"})
        return SimpleNamespace(ok=True, status_code=200, body=[], headers={"content-type": "application/json"})

    async def _fake_put(url, params=None, headers=None, files=None):
        put_calls.append({"url": url, "params": params, "headers": headers, "files": files})
        if put_queue:
            return put_queue.pop(0)
        fname = files["files"][0] if files and "files" in files else "file.txt"
        return SimpleNamespace(
            ok=True,
            status_code=200,
            body={"success": [{"id": 77, "task_id": 42, "file": {"name": fname, "size": 123, "mime": "text/markdown"}}]},
            headers={"content-type": "application/json"},
        )

    async def _fake_delete(url, params=None, headers=None):
        delete_calls.append({"url": url, "params": params, "headers": headers})
        if delete_responses:
            for key in sorted(delete_responses.keys(), key=len, reverse=True):
                if url.endswith(key):
                    return delete_responses[key]
        return SimpleNamespace(ok=True, status_code=200, body={"deleted": True}, headers={})

    ctx = SimpleNamespace(
        user=SimpleNamespace(imperal_id="imp_u_test"),
        http=SimpleNamespace(
            get=AsyncMock(side_effect=_fake_get),
            put=AsyncMock(side_effect=_fake_put),
            delete=AsyncMock(side_effect=_fake_delete),
        ),
        secrets=SimpleNamespace(get=AsyncMock(return_value="test-key")),
        put_calls=put_calls,
        get_calls=get_calls,
        delete_calls=delete_calls,
    )
    return ctx


def _walk_nodes(node):
    if isinstance(node, dict):
        if "type" in node and "props" in node:
            yield node
        for v in node.values():
            yield from _walk_nodes(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_nodes(item)


@pytest.mark.asyncio
async def test_upload_task_attachment_agent_text_and_sanitization(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    ctx = _make_attachment_ctx()

    res = await ha.upload_task_attachment(
        ctx,
        ha.UploadTaskAttachmentParams(
            task_id=42,
            filename="../../docs/handoff.md",
            content="# План для Вебби\n\nСделай деплой v0.23.1",
        ),
    )

    assert res.status == "success"
    assert len(ctx.put_calls) == 1
    sent_name, sent_bytes, sent_ct = ctx.put_calls[0]["files"]["files"]
    assert sent_name == "handoff.md"
    assert sent_bytes == "# План для Вебби\n\nСделай деплой v0.23.1".encode("utf-8")
    assert sent_ct == "text/markdown"
    assert res.data["uploaded"][0]["attachment_id"] == 77
    assert res.data["uploaded"][0]["filename"] == "handoff.md"
    assert "refresh_panels" in res.data


@pytest.mark.asyncio
async def test_upload_task_attachment_agent_base64_and_panel_multi(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    raw = b"\x89PNG\r\n\x1a\nfake-png"
    b64 = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")

    ctx = _make_attachment_ctx()
    res = await ha.upload_task_attachment(
        ctx,
        ha.UploadTaskAttachmentParams(task_id=42, filename="shot.png", content_base64=b64),
    )
    assert res.status == "success"
    sent_name, sent_bytes, sent_ct = ctx.put_calls[0]["files"]["files"]
    assert sent_name == "shot.png"
    assert sent_bytes == raw
    assert sent_ct == "image/png"

    # Panel ui.FileUpload(multiple=True) backward compatibility
    ctx2 = _make_attachment_ctx()
    res2 = await ha.upload_task_attachment(
        ctx2,
        ha.UploadTaskAttachmentParams(
            task_id=42,
            files=[
                {"name": "a.txt", "data_base64": base64.b64encode(b"hello").decode("ascii"), "content_type": "text/plain"},
                {"name": "b.json", "data_base64": base64.b64encode(b'{"ok":true}').decode("ascii"), "content_type": "application/json"},
            ],
        ),
    )
    assert res2.status == "success"
    assert len(ctx2.put_calls) == 2
    assert len(res2.data["uploaded"]) == 2


@pytest.mark.asyncio
async def test_upload_task_attachment_validation_and_413(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    ctx = _make_attachment_ctx()

    res_empty = await ha.upload_task_attachment(ctx, ha.UploadTaskAttachmentParams(task_id=42))
    assert res_empty.status == "error"
    assert res_empty.error_code == VALIDATION_MISSING_FIELD

    ctx_413 = _make_attachment_ctx(
        put_responses=[SimpleNamespace(ok=False, status_code=413, body={"detail": "File too large"}, headers={})]
    )
    res_413 = await ha.upload_task_attachment(
        ctx_413,
        ha.UploadTaskAttachmentParams(task_id=42, filename="big.log", content="x" * 100),
    )
    assert res_413.status == "error"
    assert res_413.error_code == TASKS_ATTACHMENT_TOO_LARGE


@pytest.mark.asyncio
async def test_read_task_attachment_text_by_filename_and_pagination(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    long_md = "# Spec\n" + ("Line of instruction for Ignat Webbee.\n" * 30)

    ctx = _make_attachment_ctx(
        get_responses={
            "/v1/tasks/42/attachments": [
                {"id": 10, "task_id": 42, "created": "2026-12-09T10:00:00Z", "file": {"name": "handoff.md", "size": 50, "mime": "text/markdown"}},
                {"id": 11, "task_id": 42, "created": "2026-12-10T12:00:00Z", "file": {"name": "handoff.md", "size": len(long_md.encode()), "mime": "text/markdown"}},
            ],
            "/v1/tasks/42/attachments/11": SimpleNamespace(
                ok=True,
                status_code=200,
                body=long_md,
                headers={"content-type": "application/octet-stream", "content-disposition": 'attachment; filename="handoff.md"'},
            ),
        }
    )

    # Reads newest matching file by name with pagination
    res1 = await ha.read_task_attachment(
        ctx,
        ha.ReadTaskAttachmentParams(task_id=42, filename="HANDOFF.MD", offset=0, limit=256),
    )
    assert res1.status == "success"
    assert res1.data.attachment_id == 11
    assert res1.data.filename == "handoff.md"
    assert res1.data.content_type == "text/markdown"
    assert res1.data.is_text is True
    assert res1.data.encoding == "utf-8"
    assert res1.data.truncated is True
    assert res1.data.next_offset == 256
    assert res1.data.content == long_md[:256]
    assert res1.ui is not None

    # Read remaining page
    res2 = await ha.read_task_attachment(
        ctx,
        ha.ReadTaskAttachmentParams(task_id=42, attachment_id="attachment_11", offset=256, limit=2000),
    )
    assert res2.status == "success"
    assert res2.data.truncated is False
    assert res2.data.next_offset is None
    assert res1.data.content + res2.data.content == long_md


@pytest.mark.asyncio
async def test_read_task_attachment_json_and_binary_modes(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    # 1) Parsed JSON body from ctx.http
    ctx_json = _make_attachment_ctx(
        get_responses={
            "/v1/tasks/42/attachments": [
                {"id": 20, "task_id": 42, "file": {"name": "config.json", "size": 24, "mime": "application/json"}},
            ],
            "/v1/tasks/42/attachments/20": SimpleNamespace(
                ok=True,
                status_code=200,
                body={"module": "wpanel-managed-module", "version": "0.23.1"},
                headers={"content-type": "application/json"},
            ),
        }
    )
    res_json = await ha.read_task_attachment(ctx_json, ha.ReadTaskAttachmentParams(task_id=42, attachment_id=20))
    assert res_json.status == "success"
    assert res_json.data.is_text is True
    assert '"wpanel-managed-module"' in res_json.data.content

    # 2) Raw bytes small binary -> base64
    small_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    ctx_bin_bytes = _make_attachment_ctx(
        get_responses={
            "/v1/tasks/42/attachments": [
                {"id": 21, "task_id": 42, "file": {"name": "diagram.png", "size": len(small_png), "mime": "image/png"}},
            ],
            "/v1/tasks/42/attachments/21": SimpleNamespace(
                ok=True, status_code=200, body=small_png, headers={"content-type": "image/png"},
            ),
        }
    )
    res_bin = await ha.read_task_attachment(ctx_bin_bytes, ha.ReadTaskAttachmentParams(task_id=42, attachment_id=21))
    assert res_bin.status == "success"
    assert res_bin.data.is_text is False
    assert res_bin.data.encoding == "base64"
    assert base64.b64decode(res_bin.data.content_base64) == small_png

    # 3) Corrupted string from SDK resp.text on binary PDF -> safe binary refusal
    ctx_pdf_str = _make_attachment_ctx(
        get_responses={
            "/v1/tasks/42/attachments": [
                {"id": 22, "task_id": 42, "file": {"name": "spec.pdf", "size": 4096, "mime": "application/pdf"}},
            ],
            "/v1/tasks/42/attachments/22": SimpleNamespace(
                ok=True, status_code=200, body="%PDF-1.7\x00\ufffdgarbage", headers={"content-type": "application/octet-stream"},
            ),
        }
    )
    res_pdf = await ha.read_task_attachment(ctx_pdf_str, ha.ReadTaskAttachmentParams(task_id=42, filename="spec.pdf"))
    assert res_pdf.status == "success"
    assert res_pdf.data.is_text is False
    assert res_pdf.data.encoding == "binary"
    assert res_pdf.data.content is None


@pytest.mark.asyncio
async def test_read_task_attachment_errors(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    ctx = _make_attachment_ctx(
        get_responses={
            "/v1/tasks/42/attachments": [
                {"id": 10, "task_id": 42, "file": {"name": "only.md", "size": 10}},
            ],
        }
    )

    res_missing_arg = await ha.read_task_attachment(ctx, ha.ReadTaskAttachmentParams(task_id=42))
    assert res_missing_arg.status == "error"
    assert res_missing_arg.error_code == VALIDATION_MISSING_FIELD

    res_not_found = await ha.read_task_attachment(ctx, ha.ReadTaskAttachmentParams(task_id=42, filename="missing.md"))
    assert res_not_found.status == "error"
    assert res_not_found.error_code == TASKS_ATTACHMENT_NOT_FOUND
    assert "only.md" in res_not_found.error


@pytest.mark.asyncio
async def test_get_task_includes_attachments_and_panel_renders_raw_vikunja_shape(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    ctx = _make_attachment_ctx(
        get_responses={
            "/v1/tasks/42": {
                "id": 42,
                "title": "Handoff task",
                "description": "<p>See attached file</p>",
                "done": False,
                "priority": 3,
                "project_id": 1,
                "assignees": [],
                "labels": [],
            },
            "/v1/tasks/42/attachments": [
                {"id": 55, "task_id": 42, "created": "2026-12-10T10:00:00Z", "file": {"name": "plan.md", "size": 2048, "mime": "text/markdown"}},
            ],
        }
    )

    res = await hc.get_task(ctx, hc.GetTaskParams(task_id=42))
    assert res.status == "success"
    assert len(res.data.attachments) == 1
    assert res.data.attachments[0].attachment_id == 55
    assert res.data.attachments[0].filename == "plan.md"
    assert "plan.md" in res.summary

    # Verify panel _attachments_section renders raw Vikunja shape AND wires Open / Read -> read_task_attachment
    card = panels_task._attachments_section(
        42,
        [{"id": 55, "task_id": 42, "file": {"name": "plan.md", "size": 2048}}],
    )
    tree = card.to_dict()
    nodes = list(_walk_nodes(tree))
    list_items = [n for n in nodes if n["type"] == "ListItem"]
    assert len(list_items) == 1
    assert list_items[0]["props"]["title"] == "plan.md"
    actions = list_items[0]["props"]["actions"]
    assert any(a["on_click"]["function"] == "read_task_attachment" and a["on_click"]["params"]["attachment_id"] == 55 for a in actions)
