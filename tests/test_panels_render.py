"""Tests for redesigned tasks panels (Kanban cards, DataTable, Drag & Bulk, Task Detail) and handler contracts."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import _task_create_form
import handlers_attachments as ha
import handlers_collab as hcol
import handlers_crud as hc
import handlers_organize as ho
import handlers_structure as hs
import panels
import panels_editor
import panels_task


def _make_ctx(get_map: dict, post_map: dict | None = None, delete_map: dict | None = None):
    async def _fake_get(url, params=None, headers=None):
        # Match longest suffix first so /views/10/tasks beats /views
        for key in sorted(get_map.keys(), key=len, reverse=True):
            if url.endswith(key):
                return SimpleNamespace(ok=True, status_code=200, body=get_map[key])
        return SimpleNamespace(ok=True, status_code=200, body=[])

    async def _fake_post(url, json=None, params=None, headers=None):
        if post_map:
            for key in sorted(post_map.keys(), key=len, reverse=True):
                if url.endswith(key):
                    return SimpleNamespace(ok=True, status_code=200, body=post_map[key])
        return SimpleNamespace(ok=True, status_code=200, body={"ok": True})

    async def _fake_delete(url, params=None, headers=None):
        if delete_map:
            for key in sorted(delete_map.keys(), key=len, reverse=True):
                if url.endswith(key):
                    return SimpleNamespace(ok=True, status_code=200, body=delete_map[key])
        return SimpleNamespace(ok=True, status_code=200, body={"deleted": True})

    return SimpleNamespace(
        user=SimpleNamespace(imperal_id="imp_u_test"),
        http=SimpleNamespace(
            get=AsyncMock(side_effect=_fake_get),
            post=AsyncMock(side_effect=_fake_post),
            delete=AsyncMock(side_effect=_fake_delete),
        ),
        secrets=SimpleNamespace(get=AsyncMock(return_value="test_key")),
    )


def _walk_nodes(node):
    """Yield every serialized UINode dict in a recursive tree."""
    if isinstance(node, dict):
        if "type" in node and "props" in node:
            yield node
        for v in node.values():
            yield from _walk_nodes(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_nodes(item)


@pytest.mark.asyncio
async def test_sidebar_disconnected_and_connected(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    ctx_off = _make_ctx({"/v1/connection": {"connected": False}})
    node_off = await panels.tasks_sidebar(ctx_off)
    d_off = node_off.to_dict()
    assert d_off["type"] in ("Stack", "stack", "Column", "column")

    ctx_on = _make_ctx({
        "/v1/connection": {"connected": True, "base_url": "https://tasks.example.com", "username": "alice"},
        "/v1/projects": [{"id": 1, "title": "Inbox", "is_archived": False}],
        "/v1/notifications/status": {"enabled": True},
    })
    node_on = await panels.tasks_sidebar(ctx_on, active_project_id="1")
    d_on = node_on.to_dict()
    assert d_on is not None

    node_new = await panels.tasks_sidebar(ctx_on, view="new_project")
    assert node_new.to_dict() is not None


@pytest.mark.asyncio
async def test_kanban_board_renders_cards_drag_bulk_and_table(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    sample_tasks = [
        {
            "id": 10,
            "title": "Ship Kanban cards",
            "description": (
                '<ul data-type="taskList">'
                '<li data-type="taskItem" data-checked="true"><p>Design</p></li>'
                '<li data-type="taskItem" data-checked="false"><p>Test</p></li>'
                "</ul>"
            ),
            "done": False,
            "priority": 4,
            "due_date": "2026-12-01T12:00:00Z",
            "bucket_id": 100,
            "project_id": 1,
            "assignees": [{"id": 1, "username": "alice"}],
            "labels": [{"id": 1, "title": "ui"}],
            "related_tasks": {"subtask": [{"id": 11, "title": "Write tests", "done": False}]},
        },
        {
            "id": 11,
            "title": "Write tests",
            "done": False,
            "priority": 2,
            "bucket_id": 100,
            "project_id": 1,
        },
    ]
    ctx = _make_ctx({
        "/v1/connection": {"connected": True, "base_url": "https://tasks.example.com", "username": "alice"},
        "/v1/projects/1": {"id": 1, "title": "Core", "description": "Main board"},
        "/v1/projects/1/users": [{"id": 1, "username": "alice"}],
        "/v1/projects/1/views": [{"id": 10, "view_kind": "kanban"}],
        "/v1/projects/1/views/10/tasks": [
            {"id": 100, "title": "In Progress", "limit": 3, "tasks": sample_tasks},
            {"id": 101, "title": "Done", "limit": 0, "tasks": []},
        ],
        "/v1/tasks/all": sample_tasks,
    })

    board_node = await panels_editor.tasks_board(ctx, project_id="1")
    tree = board_node.to_dict()
    nodes = list(_walk_nodes(tree))
    types = {n["type"] for n in nodes}

    # Board must include real Kanban ui.Card cards, Tabs, Stats, Progress, Menu, DataTable, and List
    assert {"Card", "Tabs", "Stats", "Progress", "Menu", "DataTable", "List"}.issubset(types)

    # Verify all 5 board tabs exist
    tabs_node = next(n for n in nodes if n["type"] == "Tabs")
    tab_ids = [t["id"] for t in tabs_node["props"]["tabs"]]
    assert tab_ids == ["board", "in_progress", "urgent", "drag_bulk", "table"]

    # Verify interactive Kanban card has on_click, footer, and Move → Done action
    task_cards = [n for n in nodes if n["type"] == "Card" and n["props"].get("title") == "Ship Kanban cards"]
    assert len(task_cards) >= 1
    card_props = task_cards[0]["props"]
    assert card_props["on_click"]["function"] == "__panel__editor"
    assert card_props["on_click"]["params"]["task_id"] == "10"
    assert "footer" in card_props

    # Verify DataTable has rows and on_row_click
    table_node = next(n for n in nodes if n["type"] == "DataTable")
    assert len(table_node["props"]["rows"]) == 1
    assert table_node["props"]["rows"][0]["id"] == "10"
    assert table_node["props"]["on_row_click"]["function"] == "__panel__editor"

    # Smart views also render Cards + List & Bulk + Table
    for view_name in ("today", "upcoming", "overdue"):
        smart_node = await panels_editor.tasks_board(ctx, view=view_name)
        smart_nodes = list(_walk_nodes(smart_node.to_dict()))
        smart_tabs = next(n for n in smart_nodes if n["type"] == "Tabs")
        assert [t["id"] for t in smart_tabs["props"]["tabs"]] == ["cards", "list", "table"]


@pytest.mark.asyncio
async def test_datatable_row_click_routes_to_task_detail(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    ctx = _make_ctx({
        "/v1/tasks/42": {
            "id": 42,
            "title": "Opened via DataTable",
            "description": "<p>Body</p>",
            "done": False,
            "priority": 3,
            "due_date": "2026-12-10T00:00:00Z",
            "project_id": 1,
            "bucket_id": 100,
            "assignees": [],
            "labels": [],
        },
        "/v1/tasks/42/comments": [],
        "/v1/tasks/42/attachments": [],
        "/v1/projects/1/views": [{"id": 10, "view_kind": "kanban"}],
        "/v1/projects/1/views/10/tasks": [{"id": 100, "title": "To Do"}, {"id": 101, "title": "Done"}],
        "/v1/projects": [{"id": 1, "title": "Core", "is_archived": False}],
        "/v1/labels": [],
    })

    # Simulate DataTable on_row_click passing row={"id": "42"} without explicit task_id
    node = await panels_editor.tasks_board(ctx, project_id="1", row={"id": "42", "title": "Opened via DataTable"})
    tree = node.to_dict()
    nodes = list(_walk_nodes(tree))
    assert any(n["type"] == "Text" and "Opened via DataTable" in str(n["props"].get("content", "")) for n in nodes)


@pytest.mark.asyncio
async def test_task_detail_and_create_form(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    ctx = _make_ctx({
        "/v1/tasks/42": {
            "id": 42,
            "title": "Polish panels",
            "description": '<ul data-type="taskList"><li data-type="taskItem" data-checked="true"><p>Done item</p></li></ul><p>Body</p>',
            "done": False,
            "priority": 3,
            "due_date": "2026-12-10T00:00:00Z",
            "project_id": 1,
            "bucket_id": 100,
            "assignees": [{"id": 1, "username": "alice"}],
            "labels": [{"id": 2, "title": "sdk"}],
            "created": "2026-12-01T10:00:00Z",
            "updated": "2026-12-07T12:00:00Z",
        },
        "/v1/tasks/42/comments": [{"id": 1, "comment": "Looks great", "author": {"username": "bob"}, "created": "2026-12-07T10:00:00Z"}],
        "/v1/tasks/42/attachments": [{"attachment_id": 5, "filename": "spec.pdf", "size": 2048}],
        "/v1/projects/1/views": [{"id": 10, "view_kind": "kanban"}],
        "/v1/projects/1/views/10/tasks": [{"id": 100, "title": "To Do"}, {"id": 101, "title": "Done"}],
        "/v1/projects": [{"id": 1, "title": "Core", "is_archived": False}],
        "/v1/labels": [{"id": 2, "title": "sdk"}, {"id": 3, "title": "ui"}],
    })

    detail_node = await panels_task.render_task_detail(ctx, task_id="42")
    detail_tree = detail_node.to_dict()
    detail_nodes = list(_walk_nodes(detail_tree))
    detail_types = {n["type"] for n in detail_nodes}
    assert {"Tabs", "KeyValue", "Progress", "Form", "Menu", "FileUpload", "RichEditor", "Grid"}.issubset(detail_types)

    # Verify checklist management (add_checklist_item + delete_checklist_item) & label creation present
    forms = [n["props"].get("action") for n in detail_nodes if n["type"] == "Form"]
    assert "update_task" in forms
    assert "add_checklist_item" in forms
    assert "create_subtask" in forms
    assert "add_comment" in forms
    assert "create_label" in forms

    create_node = await _task_create_form.render_create_form(ctx, project_id="1", bucket_id="100")
    create_tree = create_node.to_dict()
    assert create_tree is not None
    create_forms = [n for n in _walk_nodes(create_tree) if n["type"] == "Form"]
    assert create_forms[0]["props"]["action"] == "create_task"


def test_form_and_bulk_param_coercion():
    # Date normalization YYYY-MM-DD -> ISO UTC & empty string -> None
    ct = hc.CreateTaskParams(title="Test", due_date="2026-12-31", priority="", bucket_id="", project_id="12")
    assert ct.due_date == "2026-12-31T23:59:59Z"
    assert ct.priority is None
    assert ct.bucket_id is None
    assert ct.project_id == 12

    ut = hc.UpdateTaskParams(task_id=5, due_date="", priority="3", percent_done="")
    assert ut.due_date is None
    assert ut.priority == 3
    assert ut.percent_done is None

    sd = ho.SetDueDateParams(task_id=5, due_date="2026-12-20")
    assert sd.due_date == "2026-12-20T23:59:59Z"

    # Bucket limit & label hex color coercion
    cb = hs.CreateBucketParams(project_id=1, title="QA", limit="")
    assert cb.limit is None
    rb = hs.RenameBucketParams(project_id=1, bucket_id=2, title="Review", limit="5")
    assert rb.limit == 5
    cl = hs.CreateLabelParams(title="urgent", hex_color="#ff5500")
    assert cl.hex_color == "ff5500"
    cl_empty = hs.CreateLabelParams(title="plain", hex_color="")
    assert cl_empty.hex_color is None

    # Drag & drop + bulk selection id coercion (with task_/sub_/attachment_ prefixes)
    mv = ho.MoveToBucketParams(source_id="task_77", bucket_id="100")
    assert mv.task_id == 77
    assert mv.bucket_id == 100

    dt = hc.DeleteTasksParams(ids=["task_10", "sub_11", "12"])
    assert dt.task_ids == [10, 11, 12]

    cmp_t = hc.CompleteTasksParams(ids=["task_20", 21])
    assert cmp_t.task_ids == [20, 21]

    da = ha.DeleteTaskAttachmentsParams(task_id=42, ids=["attachment_5", "6"])
    assert da.attachment_ids == [5, 6]


@pytest.mark.asyncio
async def test_comment_update_and_delete_emit_refresh_panels(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")
    ctx = _make_ctx(
        {},
        post_map={"/v1/tasks/42/comments/7": {"id": 7, "comment": "Edited"}},
        delete_map={"/v1/tasks/42/comments/7": {"deleted": True}},
    )
    res_upd = await hcol.update_comment(ctx, hcol.UpdateCommentParams(task_id=42, comment_id=7, comment="Edited"))
    assert res_upd.status == "success"
    assert res_upd.data.get("refresh_panels") == ["editor"]

    res_del = await hcol.delete_comment(ctx, hcol.DeleteCommentParams(task_id=42, comment_id=7))
    assert res_del.status == "success"
    assert res_del.data.get("refresh_panels") == ["editor"]
