"""tasks · Kanban board panel (slot=center, deployer-safe DUI).

Renders project tasks grouped by Vikunja Kanban columns using interactive
ui.Card Kanban cards, a Drag & Drop + Bulk selection view, and a sortable
ui.DataTable view.

Board views:
  - task_id=N / mode=new  → task detail / create form (delegated to panels_task)
  - view=today|upcoming|overdue → smart views (Cards, List & Bulk, Table)
  - project_id=N          → project Kanban board (Board, In Progress, Urgent, Drag & Bulk, Table)
  - mode=new_bucket|edit_bucket|confirm_delete_bucket → column management forms
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from imperal_sdk import ui

from app import ext, api_get, imperal_id_of, is_no_connection_error
from _board_cards import (
    build_compact_item,
    build_kanban_card,
    build_tasks_table,
    collect_child_task_ids,
    is_task_overdue,
    is_task_urgent,
    split_top_and_children,
)
from panels_task import render_task_detail, _parse_checklist  # noqa: F401 — re-exported

log = logging.getLogger("tasks.board")

# Backwards-compatible alias for tests/importers
_task_card = build_compact_item


def _subtasks_section(
    children: list[dict],
    buckets: list[dict] | None = None,
    current_bucket_id: int | None = None,
    today_str: str | None = None,
    use_cards: bool = False,
) -> Any:
    sub_done = sum(1 for c in children if c.get("done"))
    if use_cards:
        nodes = [
            build_kanban_card(c, buckets=buckets, current_bucket_id=current_bucket_id, today_str=today_str)
            for c in children
        ]
    else:
        nodes = [build_compact_item(c, today_str=today_str) for c in children]
    return ui.Section(
        title=f"Subtasks ({sub_done}/{len(children)})",
        collapsible=True,
        children=nodes,
    )


async def _find_kanban_view(ctx, imperal_id: str, project_id: int) -> dict | None:
    """Locate the Kanban view of a project. Vikunja auto-creates one per project."""
    views = await api_get(ctx, f"/v1/projects/{project_id}/views", {"imperal_id": imperal_id})
    if not isinstance(views, list):
        return None
    for v in views:
        if v.get("view_kind") in {"kanban", 4}:
            return v
    return None


def _bulk_task_actions() -> list[dict[str, Any]]:
    return [
        {"label": "Complete", "icon": "Check", "action": ui.Call("complete_tasks")},
        {"label": "Reopen", "icon": "RotateCcw", "action": ui.Call("uncomplete_tasks")},
        {"label": "Delete", "icon": "Trash2", "action": ui.Call("delete_tasks")},
    ]


# ─── Panel ─────────────────────────────────────────────────────────────── #

@ext.panel(
    "editor",
    slot="center",
    title="Board",
    icon="Kanban",
    refresh=(
        "on_event:tasks.connection.created,tasks.connection.deleted,"
        "tasks.task.created,tasks.task.updated,tasks.task.completed,"
        "tasks.task.uncompleted,tasks.task.deleted,"
        "tasks.tasks.deleted,tasks.tasks.completed,tasks.tasks.reopened,"
        "tasks.task.moved,tasks.task.bucket_changed,tasks.tasks.bucket_changed,"
        "tasks.task.due_changed,tasks.task.priority_changed,"
        "tasks.task.commented,tasks.task.mentioned,"
        "tasks.task.comment_updated,tasks.task.comment_deleted,"
        "tasks.task.comments_added,tasks.task.comments_deleted,"
        "tasks.task.labeled,tasks.task.unlabeled,"
        "tasks.label.created,tasks.label.deleted,"
        "tasks.task.assigned,tasks.task.unassigned,"
        "tasks.task.attachment_uploaded,tasks.task.attachment_deleted,"
        "tasks.task.attachments_deleted,"
        "tasks.project.created,tasks.project.updated,"
        "tasks.project.archived,tasks.project.deleted,tasks.projects.deleted"
    ),
)
async def tasks_board(
    ctx,
    project_id: str = "",
    view: str = "",
    task_id: str = "",
    mode: str = "",
    bucket_id: str = "",
    **kwargs,
):
    """Single center panel: board, smart view, task detail, create form, or bucket management."""
    imperal_id = imperal_id_of(ctx)

    if not imperal_id:
        return ui.Empty(message="Sign in to use tasks.", icon="UserX")

    # DataTable on_row_click sends the clicked row dict in kwargs["row"]
    if not task_id and isinstance(kwargs.get("row"), dict):
        row_id = kwargs["row"].get("id")
        if row_id is not None and str(row_id).strip():
            task_id = str(row_id).strip()

    # ── Task detail / create form ─────────────────────────────────────
    if task_id or mode == "new":
        return await render_task_detail(
            ctx, task_id=task_id, mode=mode, project_id=project_id, bucket_id=bucket_id,
        )

    # ── Smart views ───────────────────────────────────────────────────
    if view in ("today", "upcoming", "overdue"):
        return await _render_smart_view(ctx, imperal_id, view)

    # ── Project-specific board ────────────────────────────────────────
    if not project_id:
        return ui.Empty(
            message="Select a project in the sidebar, or open Today / Upcoming / Overdue.",
            icon="Kanban",
        )

    try:
        pid = int(project_id)
    except ValueError:
        return ui.Empty(message=f"Invalid project_id: {project_id}", icon="AlertCircle")

    # ── Bucket management forms ───────────────────────────────────────
    if mode == "new_bucket":
        return _render_new_bucket_form(pid)
    if mode == "edit_bucket":
        return _render_edit_bucket_form(pid, bucket_id, kwargs.get("bucket_title", ""))
    if mode == "confirm_delete_bucket":
        return _render_confirm_delete_bucket(pid, bucket_id, kwargs.get("bucket_title", ""))

    return await _render_project_board(ctx, imperal_id, pid)


async def _render_smart_view(ctx, imperal_id: str, view: str) -> Any:
    """Smart views (Today / Upcoming / Overdue) with Cards, List & Bulk, and Table tabs."""
    filters = {
        "today": "done = false && due_date >= now/d && due_date < now/d+1d",
        "upcoming": "done = false && due_date >= now && due_date < now+7d",
        "overdue": "done = false && due_date < now && due_date > 1970-01-01",
    }
    meta = {
        "today": ("Today", "Tasks due before midnight", "Sun"),
        "upcoming": ("Upcoming", "Tasks due in the next 7 days", "Calendar"),
        "overdue": ("Overdue", "Open tasks past their due date", "AlertTriangle"),
    }
    title, subtitle, icon = meta[view]

    resp = await api_get(ctx, "/v1/tasks/all", {
        "imperal_id": imperal_id,
        "filter": filters[view],
        "sort_by": "due_date" if view != "overdue" else "-priority",
        "per_page": 100,
    })
    if isinstance(resp, dict) and is_no_connection_error(resp):
        return ui.Empty(
            message="Connect your Vikunja in the sidebar to see tasks.",
            icon="Plug",
        )
    tasks = resp if isinstance(resp, list) else []

    if not tasks:
        return ui.Stack([
            _header(title, subtitle=subtitle, icon=icon),
            ui.Empty(
                message="All clear — no tasks match this view.",
                icon="CheckCircle2",
                action=ui.Call("__panel__editor", note_id="new", mode="new", project_id=""),
            ),
        ], direction="v", gap=3)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    child_ids = collect_child_task_ids(tasks)
    top, children = split_top_and_children(tasks, child_ids)

    urgent_count = sum(1 for t in top if (t.get("priority") or 0) >= 4)
    high_count = sum(1 for t in top if (t.get("priority") or 0) == 3)
    stats_strip = ui.Stats([
        ui.Stat(label="Tasks", value=len(top), icon=icon, color="red" if view == "overdue" else "blue"),
        ui.Stat(label="Urgent / Critical", value=urgent_count, icon="Flame", color="red" if urgent_count else "gray"),
        ui.Stat(label="High Priority", value=high_count, icon="ArrowUp", color="amber" if high_count else "gray"),
    ], columns=3)

    # Cards tab
    cards_children: list[Any] = []
    if top:
        cards_children.append(
            ui.Grid(
                [build_kanban_card(t, today_str=today_str) for t in top],
                columns=2,
                gap=3,
            )
        )
    if children:
        cards_children.append(_subtasks_section(children, today_str=today_str, use_cards=True))

    # Compact list + bulk actions tab
    list_children: list[Any] = []
    if top:
        list_children.append(ui.List(
            items=[build_compact_item(t, today_str=today_str) for t in top],
            searchable=True,
            selectable=True,
            bulk_actions=_bulk_task_actions(),
        ))
    if children:
        list_children.append(_subtasks_section(children, today_str=today_str, use_cards=False))

    smart_tabs = ui.Tabs(
        tabs=[
            {
                "id": "cards",
                "label": f"Cards ({len(top)})",
                "content": ui.Stack(cards_children, direction="v", gap=3) if cards_children
                else ui.Text("—", variant="caption"),
            },
            {
                "id": "list",
                "label": "List & Bulk",
                "content": ui.Card(
                    title=f"{title} ({len(top)})",
                    content=ui.Stack(list_children, direction="v", gap=2) if list_children
                    else ui.Text("—", variant="caption"),
                ),
            },
            {
                "id": "table",
                "label": "Table",
                "content": build_tasks_table(top, today_str=today_str),
            },
        ],
        default_tab=0,
    )

    return ui.Stack([
        _header(title, subtitle=subtitle, icon=icon, count=len(top)),
        stats_strip,
        smart_tabs,
    ], direction="v", gap=3)


async def _render_project_board(ctx, imperal_id: str, project_id: int) -> Any:
    """Kanban board for a specific project with interactive cards, Drag & Bulk, and Table views."""
    project = await api_get(ctx, f"/v1/projects/{project_id}", {"imperal_id": imperal_id})
    if isinstance(project, dict) and project.get("status") == "error":
        if is_no_connection_error(project):
            return ui.Empty(
                message="Connect your Vikunja in the sidebar to see this project.",
                icon="Plug",
            )
        return ui.Empty(message=f"Project not found: {project.get('detail')}", icon="AlertCircle")

    proj_title = project.get("title", f"Project #{project_id}")
    proj_desc = (project.get("description") or "").strip()

    kanban = await _find_kanban_view(ctx, imperal_id, project_id)
    if kanban is None:
        return ui.Empty(
            message=f"No Kanban view for '{proj_title}' — strange, should be auto-created.",
            icon="AlertCircle",
        )
    view_id = kanban["id"]

    members_resp = await api_get(ctx, f"/v1/projects/{project_id}/users", {"imperal_id": imperal_id})
    members = members_resp if isinstance(members_resp, list) else []

    buckets = await api_get(
        ctx,
        f"/v1/projects/{project_id}/views/{view_id}/tasks",
        {"imperal_id": imperal_id},
    )
    if not isinstance(buckets, list):
        buckets = []

    bucket_names: dict[int, str] = {}
    all_tasks: list[dict] = []
    for b in buckets:
        bid = b.get("id")
        if bid is not None:
            bucket_names[bid] = b.get("title", f"Column #{bid}")
        for t in (b.get("tasks") or []):
            if bid is not None and not t.get("bucket_id"):
                t = {**t, "bucket_id": bid}
            all_tasks.append(t)

    child_ids = collect_child_task_ids(all_tasks)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # ── Project statistics banner ─────────────────────────────────────
    total_tasks = len(all_tasks)
    done_count = sum(1 for t in all_tasks if t.get("done"))
    open_count = total_tasks - done_count
    overdue_count = sum(1 for t in all_tasks if is_task_overdue(t, today_str))
    urgent_count = sum(1 for t in all_tasks if is_task_urgent(t, today_str))

    stats_items: list[Any] = []
    if total_tasks > 0:
        pct = int(round((done_count / total_tasks) * 100))
        stats_items.extend([
            ui.Stats([
                ui.Stat(label="Total Tasks", value=total_tasks, icon="Kanban", color="blue"),
                ui.Stat(label="Completed", value=f"{done_count} ({pct}%)", icon="CheckCircle2", color="green"),
                ui.Stat(label="Overdue", value=overdue_count, icon="AlertTriangle", color="red" if overdue_count > 0 else "gray"),
                ui.Stat(label="Columns", value=len(buckets), icon="Columns", color="purple"),
            ], columns=4),
            ui.Progress(
                value=pct,
                max=100,
                label=f"Completion · {done_count} of {total_tasks} tasks",
                color="green" if pct >= 75 else ("blue" if pct >= 40 else "amber"),
                show_value=True,
            ),
        ])

    def _column_toolbar(bid: Any, btitle: str, wip_limit: int, count: int) -> Any:
        col_menu = ui.Menu(
            items=[
                {
                    "label": "Rename / WIP limit",
                    "icon": "Pencil",
                    "on_click": ui.Call(
                        "__panel__editor",
                        note_id="bucket_manage",
                        project_id=str(project_id),
                        mode="edit_bucket",
                        bucket_id=str(bid),
                        bucket_title=btitle,
                    ),
                },
                {"separator": True},
                {
                    "label": "Delete column",
                    "icon": "Trash2",
                    "on_click": ui.Call(
                        "__panel__editor",
                        note_id="bucket_manage",
                        project_id=str(project_id),
                        mode="confirm_delete_bucket",
                        bucket_id=str(bid),
                        bucket_title=btitle,
                    ),
                },
            ],
            trigger=ui.Button("", icon="MoreHorizontal", variant="ghost", size="sm"),
        )
        left_items: list[Any] = [
            ui.Button(
                "+ Task",
                icon="Plus",
                size="sm",
                variant="secondary",
                on_click=ui.Call(
                    "__panel__editor",
                    note_id="new",
                    mode="new",
                    project_id=str(project_id),
                    bucket_id=str(bid),
                ),
            ),
        ]
        if wip_limit > 0:
            over_wip = count > wip_limit
            left_items.append(
                ui.Badge(
                    label=f"WIP {count}/{wip_limit}",
                    color="red" if over_wip else "amber",
                )
            )
        return ui.Stack(
            [
                ui.Stack(left_items, direction="h", gap=1, align="center", wrap=True),
                col_menu,
            ],
            direction="h",
            justify="between",
            align="center",
        )

    def _filter_bucket_tasks(raw_tasks: list[dict], filter_mode: str) -> list[dict]:
        if filter_mode == "in_progress":
            return [t for t in raw_tasks if not t.get("done")]
        if filter_mode == "urgent":
            return [t for t in raw_tasks if is_task_urgent(t, today_str)]
        return raw_tasks

    def _render_card_columns(filter_mode: str) -> Any:
        if not buckets:
            return ui.Empty(
                message="This project has no Kanban columns yet. Add your first column to organize tasks.",
                icon="Columns",
                action=ui.Call(
                    "__panel__editor",
                    note_id="bucket_manage",
                    project_id=str(project_id),
                    mode="new_bucket",
                ),
            )

        cols: list[Any] = []
        matching_total = 0
        for b in buckets:
            btitle = b.get("title", "?")
            bid = b.get("id")
            wip_limit = int(b.get("limit") or 0)
            raw_tasks = b.get("tasks") or []
            b_tasks = _filter_bucket_tasks(raw_tasks, filter_mode)
            matching_total += len(b_tasks)
            top, children = split_top_and_children(b_tasks, child_ids)

            bucket_body: list[Any] = [_column_toolbar(bid, btitle, wip_limit, len(raw_tasks))]
            if top:
                bucket_body.extend(
                    build_kanban_card(
                        t,
                        buckets=buckets,
                        current_bucket_id=bid,
                        today_str=today_str,
                    )
                    for t in top
                )
            elif not children:
                bucket_body.append(ui.Empty(
                    message="No tasks in this column.",
                    icon="CheckCircle2",
                ))
            if children:
                bucket_body.append(
                    _subtasks_section(
                        children,
                        buckets=buckets,
                        current_bucket_id=bid,
                        today_str=today_str,
                        use_cards=True,
                    )
                )

            col_sub = f"WIP {len(raw_tasks)}/{wip_limit}" if wip_limit > 0 else f"{len(top)} task" + ("s" if len(top) != 1 else "")
            cols.append(
                ui.Card(
                    title=f"{btitle} ({len(top)})",
                    subtitle=col_sub,
                    content=ui.Stack(children=bucket_body, direction="v", gap=2),
                )
            )

        if matching_total == 0 and filter_mode != "all":
            label = "tasks in progress" if filter_mode == "in_progress" else "urgent tasks"
            return ui.Empty(
                message=f"No {label} in this project. Everything is on track.",
                icon="CheckCircle2",
            )

        return ui.Stack(children=cols, direction="h", gap=3, wrap=False, className="overflow-x-auto")

    def _render_drag_bulk_columns() -> Any:
        if not buckets:
            return ui.Empty(message="No columns yet.", icon="Columns")

        cols: list[Any] = []
        for b in buckets:
            btitle = b.get("title", "?")
            bid = b.get("id")
            wip_limit = int(b.get("limit") or 0)
            raw_tasks = b.get("tasks") or []
            top, children = split_top_and_children(raw_tasks, child_ids)

            drop_target = ui.ListItem(
                id=f"dropzone_{bid}",
                title=f"Drop task → {btitle}",
                icon="MoveDown",
                droppable=True,
                on_drop=ui.Call("move_to_bucket", bucket_id=bid),
            )
            bucket_body: list[Any] = [
                _column_toolbar(bid, btitle, wip_limit, len(raw_tasks)),
                ui.List(items=[drop_target]),
            ]
            if top:
                bucket_body.append(ui.List(
                    items=[build_compact_item(t, today_str=today_str) for t in top],
                    searchable=len(top) > 5,
                    selectable=True,
                    bulk_actions=_bulk_task_actions(),
                ))
            elif not children:
                bucket_body.append(ui.Empty(
                    message="Drop a task here or click + Task.",
                    icon="MoveDown",
                ))
            if children:
                bucket_body.append(_subtasks_section(children, today_str=today_str, use_cards=False))

            cols.append(
                ui.Card(
                    title=f"{btitle} ({len(top)})",
                    subtitle="Drag tasks or select for bulk actions",
                    content=ui.Stack(children=bucket_body, direction="v", gap=2),
                )
            )

        return ui.Stack(children=cols, direction="h", gap=2, wrap=False, className="overflow-x-auto")

    top_all, _ = split_top_and_children(all_tasks, child_ids)
    board_tabs = ui.Tabs(
        tabs=[
            {"id": "board", "label": f"Board ({total_tasks})", "content": _render_card_columns("all")},
            {"id": "in_progress", "label": f"In Progress ({open_count})", "content": _render_card_columns("in_progress")},
            {"id": "urgent", "label": f"Urgent ({urgent_count})", "content": _render_card_columns("urgent")},
            {"id": "drag_bulk", "label": "Drag & Bulk", "content": _render_drag_bulk_columns()},
            {
                "id": "table",
                "label": "Table",
                "content": build_tasks_table(
                    top_all,
                    bucket_names=bucket_names,
                    project_id=project_id,
                    today_str=today_str,
                ),
            },
        ],
        default_tab=0,
    )

    subtitle = proj_desc[:120] if proj_desc else f"{len(buckets)} columns · {open_count} open"
    return ui.Stack([
        _header(
            proj_title,
            subtitle=subtitle,
            icon="Kanban",
            project_id=project_id,
            members=members,
        ),
        *stats_items,
        board_tabs,
    ], direction="v", gap=3)


# ─── Header action bar ─────────────────────────────────────────────────── #

def _header(
    title: str,
    imperal_id: str = "",
    project_id: int | None = None,
    count: int | None = None,
    members: list[dict] | None = None,
    subtitle: str = "",
    icon: str = "Kanban",
) -> Any:
    label = title if count is None else f"{title} ({count})"

    actions: list[Any] = []
    if project_id is not None:
        actions.append(
            ui.Button(
                "+ Task",
                icon="Plus",
                variant="primary",
                size="sm",
                on_click=ui.Call("__panel__editor", note_id="new", mode="new", project_id=str(project_id)),
            )
        )
        actions.append(
            ui.Button(
                "+ Column",
                icon="Columns",
                variant="secondary",
                size="sm",
                on_click=ui.Call(
                    "__panel__editor",
                    note_id="bucket_manage",
                    project_id=str(project_id),
                    mode="new_bucket",
                ),
            )
        )
    else:
        actions.append(
            ui.Button(
                "+ Task",
                icon="Plus",
                variant="primary",
                size="sm",
                on_click=ui.Call("__panel__editor", note_id="new", mode="new", project_id=""),
            )
        )

    actions.append(
        ui.BackButton(
            to="Projects",
            on_click=ui.Call(
                "__panel__editor",
                note_id="board",
                task_id="",
                mode="",
                project_id="",
                bucket_id="",
                view="",
            ),
        )
    )

    title_row: list[Any] = [ui.Text(label, variant="heading")]
    if members:
        title_row.append(ui.Badge(
            label=f"{len(members)} member" + ("s" if len(members) != 1 else ""),
            color="blue",
        ))
    left_children: list[Any] = [ui.Stack(title_row, direction="h", gap=2, align="center", wrap=True)]
    if subtitle:
        left_children.append(ui.Text(subtitle, variant="caption"))

    return ui.Stack(
        [
            ui.Stack(left_children, direction="v", gap=1),
            ui.Stack(actions, direction="h", gap=1, wrap=True),
        ],
        direction="h",
        justify="between",
        align="center",
        wrap=True,
    )


# ─── Bucket management forms ───────────────────────────────────────────── #

def _bucket_form_header(title: str, project_id: int, icon: str = "Columns") -> Any:
    return ui.Stack(
        [
            ui.Stack([
                ui.Text(title, variant="heading"),
                ui.Text(f"Project #{project_id}", variant="caption"),
            ], direction="v", gap=1),
            ui.BackButton(
                to="Board",
                on_click=ui.Call(
                    "__panel__editor",
                    note_id=str(project_id),
                    project_id=str(project_id),
                    mode="",
                    bucket_id="",
                ),
            ),
        ],
        direction="h",
        justify="between",
        align="center",
        wrap=True,
    )


def _render_new_bucket_form(project_id: int) -> Any:
    return ui.Stack([
        _bucket_form_header("New Column", project_id, icon="PlusCircle"),
        ui.Card(
            title="Create Kanban Column",
            content=ui.Form(
                action="create_bucket",
                submit_label="Create column",
                defaults={"project_id": project_id},
                children=[
                    ui.Text("Column name *", variant="caption"),
                    ui.Input(placeholder="e.g. In Review", param_name="title"),
                    ui.Text("WIP limit (0 = no limit)", variant="caption"),
                    ui.Input(placeholder="Max tasks (0 = no limit)", param_name="limit"),
                ],
            ),
        ),
    ], direction="v", gap=3)


def _render_edit_bucket_form(project_id: int, bucket_id: str, bucket_title: str) -> Any:
    try:
        bid = int(bucket_id)
    except (ValueError, TypeError):
        return ui.Empty(message="Invalid bucket ID.", icon="AlertCircle")
    return ui.Stack([
        _bucket_form_header("Rename Column", project_id, icon="Pencil"),
        ui.Card(
            title=f'Edit "{bucket_title}"',
            content=ui.Form(
                action="rename_bucket",
                submit_label="Save changes",
                defaults={"project_id": project_id, "bucket_id": bid, "title": bucket_title},
                children=[
                    ui.Text("Column name *", variant="caption"),
                    ui.Input(placeholder="New column name", param_name="title"),
                    ui.Text("WIP limit (0 = no limit)", variant="caption"),
                    ui.Input(placeholder="Max tasks (0 = no limit)", param_name="limit"),
                ],
            ),
        ),
    ], direction="v", gap=3)


def _render_confirm_delete_bucket(project_id: int, bucket_id: str, bucket_title: str) -> Any:
    try:
        bid = int(bucket_id)
    except (ValueError, TypeError):
        return ui.Empty(message="Invalid bucket ID.", icon="AlertCircle")
    return ui.Stack([
        _bucket_form_header("Delete Column", project_id, icon="Trash2"),
        ui.Alert(
            title=f'Delete "{bucket_title}"?',
            message=(
                f'Tasks currently in "{bucket_title}" will be moved to the default column. '
                "This action cannot be undone."
            ),
            type="warning",
        ),
        ui.Card(
            title="Confirm deletion",
            content=ui.Form(
                action="delete_bucket",
                submit_label="Delete column",
                defaults={"project_id": project_id, "bucket_id": bid},
                children=[],
            ),
        ),
    ], direction="v", gap=3)
