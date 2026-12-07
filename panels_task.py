"""tasks · Task detail renderer (UIKit-Next, SDK 6.18.1 — called by panels_editor).

Modes:
  - mode=new + project_id=N   → blank form to create task in project N
  - task_id=N                 → load task + render structured tabbed detail view
  - empty                     → redirect to board via empty state
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from imperal_sdk import ui

from app import api_get, imperal_id_of, is_no_connection_error
from _task_checklist import _parse_checklist, _strip_tasklist, _toggle_checklist_item  # noqa: F401 — re-exported
from _task_create_form import render_create_form, _priority_options, _header_bar

log = logging.getLogger("tasks.task")


def _iso_to_date(iso: str | None) -> str:
    if not iso or iso.startswith("0001-"):
        return ""
    return iso[:10]


def _priority_badge(prio: int) -> Any | None:
    mapping = {
        1: ("Low", "blue"),
        2: ("Medium", "yellow"),
        3: ("High", "amber"),
        4: ("Urgent", "red"),
        5: ("Critical", "red"),
    }
    if prio not in mapping:
        return None
    label, color = mapping[prio]
    return ui.Badge(label=label, color=color)


async def render_task_detail(
    ctx,
    task_id: str = "",
    mode: str = "",
    project_id: str = "",
    bucket_id: str = "",
    **kwargs,
):
    imperal_id = imperal_id_of(ctx)
    if not imperal_id:
        return ui.Empty(message="Sign in to use tasks.", icon="UserX")

    if mode == "new":
        return await render_create_form(ctx, project_id, bucket_id)

    if not task_id:
        return ui.Empty(
            message="Select a task on the board, or click + Task to create one.",
            icon="CheckSquare",
        )

    try:
        tid = int(task_id)
    except ValueError:
        return ui.Empty(message=f"Invalid task_id: {task_id}", icon="AlertCircle")

    task = await api_get(ctx, f"/v1/tasks/{tid}", {"imperal_id": imperal_id})
    if isinstance(task, dict) and task.get("status") == "error":
        if is_no_connection_error(task):
            return ui.Empty(
                message="Connect your Vikunja in the sidebar to see this task.",
                icon="Plug",
            )
        return ui.Empty(message=f"Task not found: {task.get('detail')}", icon="AlertCircle")

    if not isinstance(task, dict):
        return ui.Empty(message="Unexpected response from bridge.", icon="AlertCircle")

    comments_raw = await api_get(ctx, f"/v1/tasks/{tid}/comments", {"imperal_id": imperal_id})
    comments = comments_raw if isinstance(comments_raw, list) else []

    attachments_raw = await api_get(ctx, f"/v1/tasks/{tid}/attachments", {"imperal_id": imperal_id})
    attachments = attachments_raw if isinstance(attachments_raw, list) else []

    all_labels_raw = await api_get(ctx, "/v1/labels", {"imperal_id": imperal_id})
    all_labels = all_labels_raw if isinstance(all_labels_raw, list) else []

    if not (task.get("related_tasks") or {}).get("subtask"):
        fallback = await api_get(ctx, f"/v1/tasks/{tid}/subtasks", {"imperal_id": imperal_id})
        if isinstance(fallback, list) and fallback:
            task.setdefault("related_tasks", {})["subtask"] = fallback

    return _render_edit_form(task, comments, attachments, all_labels)


def _render_edit_form(
    task: dict,
    comments: list[dict],
    attachments: list[dict] | None = None,
    all_labels: list[dict] | None = None,
) -> Any:
    tid = task["id"]
    title = task.get("title") or "?"
    desc = task.get("description") or ""
    due = _iso_to_date(task.get("due_date"))
    prio = task.get("priority") or 0
    done = task.get("done", False)
    project_id = task.get("project_id", 0)
    assignees = task.get("assignees") or []
    labels = task.get("labels") or []
    attachments_list = attachments or []

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    is_overdue = bool(due and not done and due < today_str)

    actions: list[Any] = [
        ui.BackButton(
            to="Board",
            on_click=ui.Call(
                "__panel__editor",
                note_id=str(project_id),
                project_id=str(project_id),
                task_id="",
                mode="",
                bucket_id="",
            ),
        ),
    ]
    if not done:
        actions.append(ui.Button(
            "Complete",
            icon="Check",
            variant="primary",
            size="sm",
            on_click=ui.Call("complete_task", task_id=tid),
        ))
    else:
        actions.append(ui.Button(
            "Reopen",
            icon="RotateCcw",
            variant="secondary",
            size="sm",
            on_click=ui.Call("uncomplete_task", task_id=tid),
        ))
    actions.append(ui.Button(
        "Delete",
        icon="Trash2",
        variant="destructive",
        size="sm",
        on_click=ui.Call("delete_task", task_id=tid),
    ))

    # ── Status & metadata pills bar ──────────────────────────────────
    meta_badges: list[Any] = [
        ui.Badge(
            label="Completed" if done else ("Overdue" if is_overdue else "Open"),
            color="green" if done else ("red" if is_overdue else "blue"),
        ),
    ]
    prio_badge = _priority_badge(prio)
    if prio_badge is not None:
        meta_badges.append(prio_badge)
    if due:
        meta_badges.append(ui.Badge(
            label=f"Due {due}",
            color="red" if is_overdue else "gray",
        ))
    for lbl in labels[:5]:
        if lbl.get("title"):
            meta_badges.append(ui.Badge(label=lbl["title"], color="purple"))

    # ── Core Details Form ────────────────────────────────────────────
    edit_form = ui.Form(
        action="update_task",
        submit_label="Save changes",
        defaults={"task_id": str(tid), "title": title, "due_date": due, "priority": str(prio)},
        children=[
            ui.Text("Title *", variant="caption"),
            ui.Input(placeholder="Task title", param_name="title"),
            ui.Text("Due date (YYYY-MM-DD)", variant="caption"),
            ui.Input(placeholder="YYYY-MM-DD", param_name="due_date"),
            ui.Text("Priority", variant="caption"),
            ui.Select(param_name="priority", options=_priority_options()),
        ],
    )

    # ── Description & Checklist ──────────────────────────────────────
    desc_html = _strip_tasklist(desc) if desc else ""
    desc_edit_form = ui.Form(
        action="update_task",
        submit_label="Save description",
        defaults={"task_id": str(tid), "description": desc},
        children=[
            ui.RichEditor(
                content=desc,
                param_name="description",
                placeholder="Task description — formatting supported…",
            ),
        ],
    )
    desc_content: list[Any] = (
        [ui.Html(desc_html, sandbox=False)]
        if desc_html
        else [ui.Text("No description yet.", variant="caption")]
    )
    desc_content.append(
        ui.Section(
            title="Edit description",
            collapsible=True,
            children=[desc_edit_form],
        )
    )

    checklist_items_raw = _parse_checklist(desc)
    cl_done = sum(1 for i in checklist_items_raw if i["checked"])
    cl_total = len(checklist_items_raw)
    checklist_nodes: list[Any] = []
    if cl_total:
        cl_list_items = [
            ui.ListItem(
                id=f"cl_{idx}",
                title=("✓ " if item["checked"] else "") + item["text"],
                icon="CheckCircle2" if item["checked"] else "Circle",
                actions=[{
                    "icon": "Check" if not item["checked"] else "RotateCcw",
                    "label": "Mark done" if not item["checked"] else "Uncheck",
                    "on_click": ui.Call(
                        "toggle_checklist_item",
                        task_id=tid,
                        item_index=idx,
                        checked=not item["checked"],
                    ),
                }],
            )
            for idx, item in enumerate(checklist_items_raw)
        ]
        checklist_nodes = [ui.Card(
            title=f"Checklist ({cl_done}/{cl_total})",
            content=ui.Stack([
                ui.Progress(
                    value=int(cl_done / cl_total * 100),
                    label=f"{cl_done}/{cl_total} done",
                    color="green" if cl_done == cl_total else "blue",
                    show_value=True,
                ),
                ui.List(items=cl_list_items),
            ], gap=2),
        )]

    overview_tab = ui.Stack([
        ui.Card(title="Details", content=edit_form),
        ui.Card(title="Description", content=ui.Stack(desc_content, gap=2)),
        *checklist_nodes,
    ], gap=3)

    # ── Subtasks Tab ─────────────────────────────────────────────────
    related = task.get("related_tasks") or {}
    subtask_list = related.get("subtask") or []
    done_ct = sum(1 for s in subtask_list if s.get("done"))
    total = len(subtask_list)
    sub_items = [
        ui.ListItem(
            id=f"sub_{s['id']}",
            title=("✓ " if s.get("done") else "") + s.get("title", "?"),
            icon="CheckCircle2" if s.get("done") else "Circle",
            on_click=ui.Call(
                "__panel__editor",
                note_id=str(s["id"]),
                task_id=str(s["id"]),
                mode="",
                bucket_id="",
                view="",
            ),
            actions=(
                [
                    {"icon": "RotateCcw", "label": "Reopen",
                     "on_click": ui.Call("uncomplete_task", task_id=s["id"])},
                    {"icon": "Trash2", "label": "Delete",
                     "on_click": ui.Call("delete_task", task_id=s["id"]),
                     "confirm": f"Delete '{s.get('title', '?')}'?"},
                ]
                if s.get("done") else
                [
                    {"icon": "Check", "label": "Complete",
                     "on_click": ui.Call("complete_task", task_id=s["id"])},
                    {"icon": "Trash2", "label": "Delete",
                     "on_click": ui.Call("delete_task", task_id=s["id"]),
                     "confirm": f"Delete '{s.get('title', '?')}'?"},
                ]
            ),
        )
        for s in subtask_list
    ]
    progress_nodes = (
        [ui.Progress(
            value=int(done_ct / total * 100),
            label=f"{done_ct}/{total} done",
            color="green" if done_ct == total else "blue",
            show_value=True,
        )]
        if total else []
    )
    subtasks_tab = ui.Card(
        title=f"Subtasks ({done_ct}/{total})" if total else "Subtasks",
        content=ui.Stack([
            *progress_nodes,
            ui.List(items=sub_items) if sub_items else ui.Empty(
                message="No subtasks yet. Add one below to break down this task.",
                icon="ListChecks",
            ),
            ui.Form(
                action="create_subtask",
                submit_label="Add subtask",
                defaults={"parent_task_id": str(tid)},
                children=[
                    ui.Text("New subtask", variant="caption"),
                    ui.Input(placeholder="Subtask title…", param_name="title"),
                ],
            ),
        ], gap=2),
    )

    # ── Comments Tab ─────────────────────────────────────────────────
    comment_items = [
        ui.ListItem(
            id=f"comment_{c.get('id', i)}",
            title=f"@{c.get('author', {}).get('username', '?')}",
            subtitle=c.get("comment", ""),
            actions=[{
                "icon": "Trash2",
                "label": "Delete",
                "on_click": ui.Call("delete_comment", task_id=tid, comment_id=c["id"]),
                "confirm": "Delete this comment?",
            }],
        )
        for i, c in enumerate(comments) if c.get("id")
    ]
    comments_tab = ui.Card(
        title=f"Comments ({len(comments)})",
        content=ui.Stack([
            ui.List(items=comment_items) if comment_items else ui.Empty(
                message="No comments yet. Start the discussion below.",
                icon="MessageSquare",
            ),
            ui.Form(
                action="add_comment",
                submit_label="Post comment",
                defaults={"task_id": str(tid)},
                children=[
                    ui.Text("Comment", variant="caption"),
                    ui.Input(placeholder="Write a comment…", param_name="comment"),
                ],
            ),
            ui.Divider(),
            ui.Text(
                "Attach a file — Vikunja stores attachments on the task itself (also listed in People & Files).",
                variant="caption",
            ),
            ui.FileUpload(
                param_name="files",
                multiple=False,
                max_size_mb=20,
                on_upload=ui.Call("upload_task_attachment", task_id=tid),
            ),
        ], gap=2),
    )

    # ── People, Labels & Files Tab ───────────────────────────────────
    assignees_card = _assignees_section(tid, assignees)
    labels_card = _labels_section(tid, labels, all_labels or [])
    attachments_card = _attachments_section(tid, attachments_list)
    meta_tab = ui.Stack([
        ui.Stack([assignees_card, labels_card], direction="h", gap=3, wrap=True),
        attachments_card,
    ], gap=3)

    meta_count = len(assignees) + len(labels) + len(attachments_list)
    detail_tabs = ui.Tabs(
        tabs=[
            {"id": "overview", "label": "Overview", "content": overview_tab},
            {"id": "subtasks", "label": f"Subtasks ({done_ct}/{total})" if total else "Subtasks", "content": subtasks_tab},
            {"id": "comments", "label": f"Comments ({len(comments)})", "content": comments_tab},
            {"id": "meta", "label": f"People & Files ({meta_count})", "content": meta_tab},
        ],
        default_tab=0,
    )

    return ui.Stack([
        _header_bar(
            title,
            subtitle=f"Task #{tid}",
            icon="CheckCircle2" if done else ("AlertTriangle" if is_overdue else "Circle"),
            actions=actions,
        ),
        ui.Stack(meta_badges, direction="h", gap=1, wrap=True),
        detail_tabs,
    ], gap=3)


def _assignees_section(tid: int, assignees: list[dict]) -> Any:
    """Assign/unassign card — shows current assignees with a remove action and
    a query input that resolves to a Vikunja user via assign_task's own
    server-side lookup (same as chat: pass assignee_query, no id needed)."""
    items = [
        ui.ListItem(
            id=f"assignee_{a.get('id')}",
            title=a.get("username", "?"),
            icon="User",
            avatar=ui.Avatar(fallback=(a.get("username") or "?")[:1].upper()),
            actions=[{
                "icon": "X",
                "label": "Unassign",
                "on_click": ui.Call("unassign_task", task_id=tid, assignee_vikunja_user_id=a.get("id")),
                "confirm": f"Unassign {a.get('username', 'this user')}?",
            }],
        )
        for a in assignees if a.get("id")
    ]
    return ui.Card(
        title=f"Assignees ({len(items)})",
        content=ui.Stack([
            ui.List(items=items) if items else ui.Text("Unassigned.", variant="caption"),
            ui.Text("Add assignee", variant="caption"),
            ui.Input(
                placeholder="Name or email, press Enter…",
                param_name="assignee_query",
                on_submit=ui.Call("assign_task", task_id=tid, assignee_query="{{value}}"),
            ),
        ], gap=2),
    )


def _labels_section(tid: int, labels: list[dict], all_labels: list[dict]) -> Any:
    """Label attach/detach card. Detach is a direct button per chip; attach is a
    Select of every label on the instance that isn't already on this task."""
    items = [
        ui.ListItem(
            id=f"label_{l.get('id')}",
            title=l.get("title", "?"),
            icon="Tag",
            badge=ui.Badge(label=l.get("title", "?"), color="blue"),
            actions=[{
                "icon": "X",
                "label": "Remove label",
                "on_click": ui.Call("remove_label", task_id=tid, label_id=l.get("id")),
                "confirm": f"Remove label '{l.get('title', '?')}'?",
            }],
        )
        for l in labels if l.get("id")
    ]
    attached_ids = {l.get("id") for l in labels}
    available = [l for l in all_labels if l.get("id") not in attached_ids]
    footer: list[Any] = []
    if available:
        footer.append(ui.Text("Add label", variant="caption"))
        footer.append(ui.Select(
            options=[{"value": str(l["id"]), "label": l.get("title", "?")} for l in available],
            placeholder="Attach a label…",
            param_name="label_id",
            on_change=ui.Call("add_label", task_id=tid, label_id="{{value}}"),
        ))
    elif not items:
        footer.append(ui.Text("No labels exist yet — create one via chat (create_label).", variant="caption"))
    return ui.Card(
        title=f"Labels ({len(items)})",
        content=ui.Stack([
            ui.List(items=items) if items else ui.Text("No labels.", variant="caption"),
            *footer,
        ], gap=2),
    )


def _attachments_section(tid: int, attachments: list[dict]) -> Any:
    """Upload/list/delete card — thin panel wrapper over upload_task_attachment/
    list_task_attachments/delete_task_attachment."""
    def _fmt_size(n) -> str:
        if not isinstance(n, (int, float)) or n <= 0:
            return ""
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024:
                return f"{n:.0f}{unit}"
            n /= 1024
        return f"{n:.0f}TB"

    items = [
        ui.ListItem(
            id=f"attachment_{a.get('attachment_id')}",
            title=a.get("filename", "file"),
            subtitle=_fmt_size(a.get("size")),
            icon="Paperclip",
            actions=[{
                "icon": "Trash2",
                "label": "Delete",
                "on_click": ui.Call("delete_task_attachment", task_id=tid, attachment_id=a.get("attachment_id")),
                "confirm": f"Delete attachment '{a.get('filename', 'file')}'?",
            }],
        )
        for a in attachments if a.get("attachment_id")
    ]
    return ui.Card(
        title=f"Attachments ({len(items)})",
        content=ui.Stack([
            ui.List(
                items=items,
                selectable=True,
                bulk_actions=[
                    {"label": "Delete", "icon": "Trash2",
                     "action": ui.Call("delete_task_attachments", task_id=tid)},
                ],
            ) if items else ui.Text("No attachments yet.", variant="caption"),
            ui.Text("Attach files — up to 20MB each, stored on your own Vikunja instance.", variant="caption"),
            ui.FileUpload(
                param_name="files",
                multiple=True,
                max_size_mb=20,
                on_upload=ui.Call("upload_task_attachment", task_id=tid),
            ),
        ], gap=2),
    )
