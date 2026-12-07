"""tasks · Task create form renderer (100% deployer-safe DUI)."""
from __future__ import annotations

from typing import Any

from imperal_sdk import ui

from app import api_get, imperal_id_of


def _priority_options() -> list:
    return [
        {"value": "0", "label": "0 — None"},
        {"value": "1", "label": "1 — Low"},
        {"value": "2", "label": "2 — Medium"},
        {"value": "3", "label": "3 — High"},
        {"value": "4", "label": "4 — Urgent"},
        {"value": "5", "label": "5 — Critical"},
    ]


def _header_bar(
    title: str,
    actions: list | None = None,
    subtitle: str = "",
    icon: str = "",
) -> Any:
    """Clean, deployer-safe header bar using Stack + Text + actions."""
    left_children: list[Any] = [ui.Text(title, variant="heading")]
    if subtitle:
        left_children.append(ui.Text(subtitle, variant="caption"))
    left = ui.Stack(left_children, direction="v", gap=1)
    if not actions:
        return left
    return ui.Stack(
        [left, ui.Stack(actions, direction="h", gap=1, wrap=True)],
        direction="h",
        justify="between",
        align="center",
        wrap=True,
    )


async def render_create_form(ctx, project_id: str, bucket_id: str = "") -> Any:
    imperal_id = imperal_id_of(ctx)

    if not project_id:
        projects_resp = await api_get(ctx, "/v1/projects", {"imperal_id": imperal_id})
        projects = [
            p for p in (projects_resp if isinstance(projects_resp, list) else [])
            if not p.get("is_archived", False)
        ]
        if not projects:
            return ui.Empty(message="No projects yet — create one in the sidebar.", icon="Folder")
        items = [
            ui.ListItem(
                id=f"pick_proj_{p['id']}",
                title=p.get("title", f"#{p['id']}"),
                icon="Folder",
                on_click=ui.Call(
                    "__panel__editor",
                    note_id="new",
                    mode="new",
                    project_id=str(p["id"]),
                ),
            )
            for p in projects
        ]
        return ui.Stack([
            _header_bar(
                "New Task",
                subtitle="Choose a project for the new task",
                actions=[
                    ui.BackButton(
                        to="Board",
                        on_click=ui.Call(
                            "__panel__editor",
                            note_id="board",
                            task_id="",
                            mode="",
                            project_id="",
                            bucket_id="",
                            view="",
                        ),
                    ),
                ],
            ),
            ui.Card(
                title="Select Project",
                content=ui.List(items=items, searchable=len(items) > 5),
            ),
        ], direction="v", gap=3)

    try:
        pid = int(project_id)
    except ValueError:
        return ui.Empty(message=f"Invalid project_id: {project_id}", icon="AlertCircle")

    bucket_options: list[dict] = []
    views_resp = await api_get(ctx, f"/v1/projects/{pid}/views", {"imperal_id": imperal_id})
    if isinstance(views_resp, list):
        kanban = next((v for v in views_resp if v.get("view_kind") in {"kanban", 4}), None)
        if kanban:
            buckets_resp = await api_get(
                ctx,
                f"/v1/projects/{pid}/views/{kanban['id']}/tasks",
                {"imperal_id": imperal_id},
            )
            if isinstance(buckets_resp, list):
                bucket_options = [
                    {"value": str(b["id"]), "label": b.get("title", f"Bucket #{b['id']}")}
                    for b in buckets_resp
                ]

    row_fields: list[Any] = [
        ui.Stack([
            ui.Text("Due date (YYYY-MM-DD)", variant="caption"),
            ui.Input(placeholder="YYYY-MM-DD (optional)", param_name="due_date"),
        ], direction="v", gap=1),
        ui.Stack([
            ui.Text("Priority", variant="caption"),
            ui.Select(param_name="priority", value="0", options=_priority_options()),
        ], direction="v", gap=1),
    ]
    if bucket_options:
        row_fields.append(ui.Stack([
            ui.Text("Column", variant="caption"),
            ui.Select(
                param_name="bucket_id",
                value=str(bucket_id) if bucket_id else "",
                options=bucket_options,
            ),
        ], direction="v", gap=1))
    row_fields.append(ui.Stack([
        ui.Text("Assignee", variant="caption"),
        ui.Input(placeholder="Name or email (optional)", param_name="assignee"),
    ], direction="v", gap=1))

    form_children: list[Any] = [
        ui.Text("Task title *", variant="caption"),
        ui.Input(placeholder="What needs to be done?", param_name="title"),
        ui.Grid(row_fields, columns=2, gap=2),
        ui.Text("Description", variant="caption"),
        ui.TextArea(placeholder="Optional notes or markdown…", param_name="description", rows=4),
    ]

    defaults: dict = {"project_id": pid, "priority": "0"}
    if bucket_id:
        try:
            defaults["bucket_id"] = str(int(bucket_id))
        except (ValueError, TypeError):
            pass

    return ui.Stack([
        _header_bar(
            "New Task",
            subtitle=f"Project #{pid}",
            actions=[
                ui.BackButton(
                    to="Board",
                    on_click=ui.Call(
                        "__panel__editor",
                        note_id=project_id,
                        project_id=project_id,
                        task_id="",
                        mode="",
                        bucket_id="",
                    ),
                ),
            ],
        ),
        ui.Card(
            title="Task details",
            content=ui.Form(
                action="create_task",
                submit_label="Create task",
                defaults=defaults,
                children=form_children,
            ),
        ),
    ], direction="v", gap=3)
