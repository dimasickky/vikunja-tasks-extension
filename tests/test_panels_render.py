"""Smoke tests for UIKit-Next redesigned tasks panels (SDK 6.18.1)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import panels
import panels_editor
import panels_task
import _task_create_form


def _make_ctx(get_map: dict):
    async def _fake_get(url, params=None, headers=None):
        for key, payload in get_map.items():
            if url.endswith(key):
                return SimpleNamespace(ok=True, status_code=200, body=payload)
        return SimpleNamespace(ok=True, status_code=200, body=[])

    ctx = SimpleNamespace(
        user=SimpleNamespace(imperal_id="imp_u_test"),
        http=SimpleNamespace(get=AsyncMock(side_effect=_fake_get)),
        secrets=SimpleNamespace(get=AsyncMock(return_value="test_key")),
    )
    return ctx


@pytest.mark.asyncio
async def test_sidebar_disconnected_and_connected(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    # Disconnected state
    ctx_off = _make_ctx({"/v1/connection": {"connected": False}})
    node_off = await panels.tasks_sidebar(ctx_off)
    d_off = node_off.to_dict()
    assert d_off["type"] in ("Stack", "stack", "Column", "column")

    # Connected state
    ctx_on = _make_ctx({
        "/v1/connection": {"connected": True, "base_url": "https://tasks.example.com", "username": "alice"},
        "/v1/projects": [{"id": 1, "title": "Inbox", "is_archived": False}],
        "/v1/notifications/status": {"enabled": True},
    })
    node_on = await panels.tasks_sidebar(ctx_on, active_project_id="1")
    d_on = node_on.to_dict()
    assert d_on is not None

    # New project form view
    node_new = await panels.tasks_sidebar(ctx_on, view="new_project")
    assert node_new.to_dict() is not None


@pytest.mark.asyncio
async def test_board_and_smart_views(monkeypatch):
    monkeypatch.setenv("VIKUNJA_BRIDGE_URL", "http://bridge.local")

    sample_tasks = [
        {
            "id": 10,
            "title": "Ship UIKit-Next redesign",
            "description": "<p>Details</p>",
            "done": False,
            "priority": 4,
            "due_date": "2026-12-07T12:00:00Z",
            "bucket_id": 100,
            "project_id": 1,
            "assignees": [{"username": "alice"}],
            "labels": [{"id": 1, "title": "ui"}],
        }
    ]
    ctx = _make_ctx({
        "/v1/connection": {"connected": True, "base_url": "https://tasks.example.com", "username": "alice"},
        "/v1/projects": [{"id": 1, "title": "Core", "is_archived": False}],
        "/v1/projects/1": {"id": 1, "title": "Core", "description": "Main board"},
        "/v1/projects/1/buckets": [
            {"id": 100, "title": "In Progress", "tasks": sample_tasks},
            {"id": 101, "title": "Done", "tasks": []},
        ],
        "/v1/projects/1/tasks": sample_tasks,
        "/v1/tasks/all": sample_tasks,
    })

    board_node = await panels_editor.tasks_board(ctx, project_id="1")
    assert board_node.to_dict() is not None

    for view_name in ("today", "upcoming", "overdue"):
        smart_node = await panels_editor.tasks_board(ctx, view=view_name)
        assert smart_node.to_dict() is not None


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
        },
        "/v1/tasks/42/comments": [{"id": 1, "comment": "Looks great", "author": {"username": "bob"}, "created": "2026-12-07T10:00:00Z"}],
        "/v1/tasks/42/attachments": [{"attachment_id": 5, "filename": "spec.pdf", "size": 2048}],
        "/v1/projects/1/views": [{"id": 10, "view_kind": "kanban"}],
        "/v1/projects/1/views/10/tasks": [{"id": 100, "title": "To Do"}, {"id": 101, "title": "Done"}],
        "/v1/projects": [{"id": 1, "title": "Core", "is_archived": False}],
        "/v1/labels": [{"id": 2, "title": "sdk"}, {"id": 3, "title": "ui"}],
    })

    detail_node = await panels_task.render_task_detail(ctx, task_id="42")
    assert detail_node.to_dict() is not None

    create_node = await _task_create_form.render_create_form(ctx, project_id="1", bucket_id="100")
    assert create_node.to_dict() is not None
