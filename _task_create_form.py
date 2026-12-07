"""tasks · Task create form renderer (UIKit-Next, SDK 6.18.1)."""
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
    return ui.Header(
        text=title,
        level=2,
        subtitle=subtitle,
        icon=icon,
        actions=actions or None,
    )


async def render_create_form(ctx, project_id: str, bucket_id: str = "") -> Any:
    imperal_id = imperal_id_of(ctx)

    if not project_id:
        projects_resp = await api_get(ctx, "/v1/projects", {"imperal_id": imperal_id})
        projects = [p for p in (projects_resp if isinstance(projects_resp, list) else [])
                    if not p.get("is_archived", False)]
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
                icon="PlusCircle",
                actions=[
                    ui.BackButton(
                        to="Board",
                        on_click=ui.Call("__panel__editor", note_id="board", task_id="", mode="", project_id="", bucket_id="", view=""),
                    ),
                ],
            ),
            ui.Card(
                title=f"Select project ({len(projects)})",
                content=ui.List(items=items, searchable=len(projects) > 5, search_placeholder="Search projects…"),
            ),
        ], gap=3)

    pid = int(project_id)
    bucket_options: list = []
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

    meta_fields: list[Any] = [
        ui.DatePicker(label="Due date", placeholder="YYYY-MM-DD", param_name="due_date"),
        ui.Select(label="Priority", param_name="priority", options=_priority_options()),
    ]
    if bucket_options:
        meta_fields.append(ui.Select(label="Column", param_name="bucket_id", options=bucket_options))

    form_children = [
        ui.Input(label="Task title", placeholder="What needs to be done?", param_name="title", required=True),
        ui.Grid(meta_fields, columns=min(len(meta_fields), 3), gap=2),
        ui.Input(label="Description", placeholder="Optional notes or markdown…", param_name="description"),
    ]

    # "priority" default ensures Select has a pre-selected value even if user doesn't touch it.
    # "bucket_id" must be a string to match Select option values (which are str(b["id"])).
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
            icon="PlusCircle",
            actions=[
                ui.BackButton(
                    to="Board",
                    on_click=ui.Call("__panel__editor", note_id=project_id, project_id=project_id,
                                     task_id="", mode="", bucket_id=""),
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
    ], gap=3)
