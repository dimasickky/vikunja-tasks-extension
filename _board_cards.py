"""tasks · Kanban cards, compact list items, and DataTable builders (deployer-safe DUI)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from imperal_sdk import ui

from _task_checklist import _parse_checklist


def priority_info(p: int) -> tuple[str, str, str]:
    """Return (label, color, icon) for a Vikunja priority level (0..5)."""
    return {
        0: ("", "gray", ""),
        1: ("Low", "blue", "ArrowDown"),
        2: ("Medium", "yellow", "Minus"),
        3: ("High", "amber", "ArrowUp"),
        4: ("Urgent", "red", "AlertCircle"),
        5: ("Critical", "red", "Flame"),
    }.get(p, ("", "gray", ""))


def due_date_short(task: dict) -> str | None:
    d = task.get("due_date") or ""
    if not d or d.startswith("0001-"):
        return None
    return d[:10]


def is_task_overdue(task: dict, today_str: str | None = None) -> bool:
    if task.get("done"):
        return False
    due = due_date_short(task)
    if not due:
        return False
    today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return due < today


def is_task_urgent(task: dict, today_str: str | None = None) -> bool:
    if task.get("done"):
        return False
    return (task.get("priority") or 0) >= 4 or is_task_overdue(task, today_str)


def collect_child_task_ids(all_tasks: list[dict]) -> set[int]:
    """Set of task ids that appear as `related_tasks.subtask` of any task."""
    child_ids: set[int] = set()
    for t in all_tasks:
        for s in (t.get("related_tasks") or {}).get("subtask") or []:
            sid = s.get("id")
            if sid:
                child_ids.add(sid)
    return child_ids


def split_top_and_children(
    tasks: list[dict], child_ids: set[int]
) -> tuple[list[dict], list[dict]]:
    top = [t for t in tasks if t["id"] not in child_ids]
    children = [t for t in tasks if t["id"] in child_ids]
    return top, children


def _open_task_call(tid: int) -> Any:
    return ui.Call(
        "__panel__editor",
        note_id=str(tid),
        task_id=str(tid),
        mode="",
        bucket_id="",
        view="",
    )


def _task_primary_badge(task: dict, today_str: str) -> Any | None:
    done = bool(task.get("done"))
    prio = task.get("priority") or 0
    prio_label, prio_color, _ = priority_info(prio)
    overdue = is_task_overdue(task, today_str)
    pct = float(task.get("percent_done") or 0.0)
    subtasks = (task.get("related_tasks") or {}).get("subtask") or []
    sub_total = len(subtasks)
    sub_done = sum(1 for s in subtasks if s.get("done"))

    if overdue:
        return ui.Badge(label="Overdue", color="red")
    if done:
        return ui.Badge(label="Done", color="green")
    if prio >= 4:
        return ui.Badge(label=prio_label, color="red")
    if prio == 3:
        return ui.Badge(label=prio_label, color="amber")
    if prio in (1, 2):
        return ui.Badge(label=prio_label, color=prio_color)
    if sub_total:
        return ui.Badge(
            label=f"{sub_done}/{sub_total}",
            color="green" if sub_done == sub_total else "blue",
        )
    if pct > 0:
        return ui.Badge(label=f"{int(round(pct * 100))}%", color="blue")
    return None


def build_kanban_card(
    task: dict,
    buckets: list[dict] | None = None,
    current_bucket_id: int | None = None,
    today_str: str | None = None,
) -> Any:
    """Rich interactive Kanban card built with ui.Card(title, subtitle, content, footer, on_click)."""
    tid = task["id"]
    raw_title = task.get("title") or "?"
    done = bool(task.get("done"))
    title = f"✓ {raw_title}" if done else raw_title
    prio = task.get("priority") or 0
    prio_label, prio_color, _ = priority_info(prio)
    today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    due = due_date_short(task)
    overdue = is_task_overdue(task, today)
    pct = float(task.get("percent_done") or 0.0)

    subtasks = (task.get("related_tasks") or {}).get("subtask") or []
    sub_total = len(subtasks)
    sub_done = sum(1 for s in subtasks if s.get("done"))

    checklist = _parse_checklist(task.get("description") or "")
    cl_total = len(checklist)
    cl_done = sum(1 for item in checklist if item["checked"])

    subtitle_parts: list[str] = [f"#{tid}"]
    if due:
        subtitle_parts.append(f"Due {due}")
    if sub_total:
        subtitle_parts.append(f"{sub_done}/{sub_total} subtasks")
    if cl_total:
        subtitle_parts.append(f"{cl_done}/{cl_total} checklist")

    # ── Badges row (status + priority + up to 3 labels) ──────────────
    pills: list[Any] = []
    if overdue:
        pills.append(ui.Badge(label="Overdue", color="red"))
    elif done:
        pills.append(ui.Badge(label="Done", color="green"))
    if prio > 0 and prio_label:
        pills.append(ui.Badge(label=prio_label, color=prio_color))
    for lbl in (task.get("labels") or [])[:3]:
        ltitle = (lbl.get("title") or "").strip()
        if ltitle:
            pills.append(ui.Badge(label=ltitle, color="purple"))

    body_nodes: list[Any] = []
    if pills:
        body_nodes.append(ui.Stack(pills, direction="h", gap=1, wrap=True))

    # ── Mini progress bar when subtasks, checklist, or percent_done ──
    prog_pct = 0
    prog_label = ""
    if cl_total:
        prog_pct = int(round(cl_done / cl_total * 100))
        prog_label = f"Checklist {cl_done}/{cl_total}"
    elif sub_total:
        prog_pct = int(round(sub_done / sub_total * 100))
        prog_label = f"Subtasks {sub_done}/{sub_total}"
    elif not done and pct > 0:
        prog_pct = int(round(pct * 100))
        prog_label = f"Progress {prog_pct}%"

    if prog_label:
        body_nodes.append(
            ui.Progress(
                value=prog_pct,
                max=100,
                label=prog_label,
                color="green" if prog_pct >= 100 else "blue",
                show_value=True,
            )
        )

    # ── Assignees strip ──────────────────────────────────────────────
    assignees = task.get("assignees") or []
    if assignees:
        assignee_nodes: list[Any] = [
            ui.Avatar(fallback=(a.get("username") or "?")[:1].upper())
            for a in assignees[:3]
        ]
        names = ", ".join(f"@{a.get('username', '?')}" for a in assignees[:2])
        if len(assignees) > 2:
            names += f" +{len(assignees) - 2}"
        assignee_nodes.append(ui.Text(names, variant="caption"))
        body_nodes.append(
            ui.Stack(assignee_nodes, direction="h", gap=1, align="center", wrap=True)
        )

    # ── Footer: quick toggle + Move-to / Priority / Delete menu ──────
    menu_items: list[dict[str, Any]] = [
        {"label": "Open details", "icon": "ExternalLink", "on_click": _open_task_call(tid)},
    ]
    other_buckets = [
        b for b in (buckets or [])
        if b.get("id") is not None and b.get("id") != current_bucket_id
    ]
    if other_buckets:
        menu_items.append({"separator": True})
        for ob in other_buckets[:6]:
            menu_items.append({
                "label": f"Move → {ob.get('title', '?')}",
                "icon": "ArrowRight",
                "on_click": ui.Call("move_to_bucket", task_id=tid, bucket_id=ob["id"]),
            })

    menu_items.extend([
        {"separator": True},
        {
            "label": "Priority: Urgent",
            "icon": "Flame",
            "on_click": ui.Call("set_priority", task_id=tid, priority=4),
        },
        {
            "label": "Priority: High",
            "icon": "ArrowUp",
            "on_click": ui.Call("set_priority", task_id=tid, priority=3),
        },
        {
            "label": "Priority: Normal",
            "icon": "Minus",
            "on_click": ui.Call("set_priority", task_id=tid, priority=2),
        },
        {"separator": True},
        {
            "label": "Delete task",
            "icon": "Trash2",
            "on_click": ui.Call("delete_task", task_id=tid),
            "confirm": f"Delete task '{raw_title}'?",
        },
    ])

    footer = ui.Stack(
        [
            ui.Button(
                "Reopen" if done else "Done",
                icon="RotateCcw" if done else "Check",
                size="sm",
                variant="ghost",
                on_click=ui.Call("uncomplete_task" if done else "complete_task", task_id=tid),
            ),
            ui.Menu(
                items=menu_items,
                trigger=ui.Button("", icon="MoreHorizontal", variant="ghost", size="sm"),
            ),
        ],
        direction="h",
        justify="between",
        align="center",
    )

    content = ui.Stack(body_nodes, direction="v", gap=2) if body_nodes else None
    return ui.Card(
        title=title,
        subtitle=" · ".join(subtitle_parts),
        content=content,
        footer=footer,
        on_click=_open_task_call(tid),
    )


def build_compact_item(task: dict, today_str: str | None = None) -> Any:
    """Draggable compact ui.ListItem for Drag & Drop and bulk selection mode."""
    title = task.get("title", "?")
    tid = task["id"]
    prio = task.get("priority", 0)
    due = due_date_short(task)
    done = bool(task.get("done"))
    today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    overdue = is_task_overdue(task, today)

    subtasks = (task.get("related_tasks") or {}).get("subtask") or []
    sub_total = len(subtasks)
    sub_done = sum(1 for s in subtasks if s.get("done"))
    prio_label, _, _ = priority_info(prio)

    meta_parts: list[str] = []
    if due:
        meta_parts.append(f"Due {due}")
    if prio > 0 and prio_label:
        meta_parts.append(prio_label)
    if sub_total:
        meta_parts.append(f"{sub_done}/{sub_total} subtasks")

    assignees = task.get("assignees") or []
    avatar = None
    if assignees:
        first = assignees[0].get("username", "?")
        avatar = ui.Avatar(fallback=first[:1].upper())
        meta_parts.append(
            f"@{first} +{len(assignees) - 1}" if len(assignees) > 1 else f"@{first}"
        )

    quick_actions = [
        {
            "icon": "RotateCcw" if done else "Check",
            "label": "Reopen" if done else "Complete",
            "on_click": ui.Call("uncomplete_task" if done else "complete_task", task_id=tid),
        },
        {
            "icon": "Trash2",
            "label": "Delete",
            "on_click": ui.Call("delete_task", task_id=tid),
            "confirm": f"Delete '{title}'?",
        },
    ]

    return ui.ListItem(
        id=str(tid),
        title=title,
        subtitle=" · ".join(meta_parts) if meta_parts else "",
        icon="AlertTriangle" if overdue else ("CheckCircle2" if done else "Circle"),
        badge=_task_primary_badge(task, today),
        avatar=avatar,
        draggable=True,
        actions=quick_actions,
        on_click=_open_task_call(tid),
    )


def build_tasks_table(
    tasks: list[dict],
    bucket_names: dict[int, str] | None = None,
    project_id: int | None = None,
    today_str: str | None = None,
) -> Any:
    """Sortable ui.DataTable view of tasks with row click opening task details."""
    if not tasks:
        return ui.Empty(message="No tasks to display in table view.", icon="TableProperties")

    today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    bnames = bucket_names or {}

    columns = [
        ui.DataColumn(key="title", label="Task", sortable=True),
        ui.DataColumn(key="column", label="Column", sortable=True),
        ui.DataColumn(key="status", label="Status", sortable=True),
        ui.DataColumn(key="priority", label="Priority", sortable=True),
        ui.DataColumn(key="due", label="Due", sortable=True),
        ui.DataColumn(key="assignee", label="Assignee", sortable=True),
    ]

    rows: list[dict[str, str]] = []
    for t in tasks:
        tid = t["id"]
        done = bool(t.get("done"))
        overdue = is_task_overdue(t, today)
        status = "Done" if done else ("Overdue" if overdue else "Open")
        prio_label, _, _ = priority_info(t.get("priority") or 0)
        due = due_date_short(t) or "—"
        assignees = t.get("assignees") or []
        assignee_str = (
            ", ".join(f"@{a.get('username', '?')}" for a in assignees[:2])
            if assignees else "—"
        )
        col_name = bnames.get(t.get("bucket_id") or 0, "—")
        rows.append({
            "id": str(tid),
            "title": t.get("title", "?"),
            "column": col_name,
            "status": status,
            "priority": prio_label or "None",
            "due": due,
            "assignee": assignee_str,
        })

    return ui.DataTable(
        columns=columns,
        rows=rows,
        on_row_click=ui.Call(
            "__panel__editor",
            note_id="task_row",
            project_id=str(project_id) if project_id is not None else "",
            mode="",
            bucket_id="",
            view="",
        ),
    )
