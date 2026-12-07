"""tasks · Sidebar panel — connect-first UX (100% deployer-safe DUI).

States:
  0. not connected → connect form + real vikunja.io links (default for new users)
  1. error         → friendly Alert + retry
  2. connected     → sticky actions + smart views + searchable projects + status footer
  3. broken        → "Reconnect required" warning alert + reconnect form

Connection state is the SINGLE source of truth. We never fall back to a
shared instance, never invent placeholder content.
"""
from __future__ import annotations

import logging
from typing import Any

from imperal_sdk import ui

from app import ext, api_get, imperal_id_of, is_no_connection_error

log = logging.getLogger("tasks.panels")


# ─── Sidebar ───────────────────────────────────────────────────────────── #

@ext.panel(
    "sidebar",
    slot="left",
    title="Tasks",
    icon="Kanban",
    default_width=280,
    min_width=240,
    max_width=420,
    stale_while_revalidate=True,
    cache_ttl=60,
    refresh=(
        "on_event:tasks.connection.created,tasks.connection.deleted,"
        "tasks.task.created,tasks.task.updated,tasks.task.completed,"
        "tasks.task.uncompleted,tasks.task.deleted,"
        "tasks.tasks.deleted,tasks.tasks.completed,tasks.tasks.reopened,"
        "tasks.task.notifications_enabled,tasks.task.notifications_disabled,"
        "tasks.project.created,tasks.project.updated,"
        "tasks.project.archived,tasks.project.deleted,tasks.projects.deleted"
    ),
)
async def tasks_sidebar(ctx, view: str = "main", active_project_id: str = "", **kwargs):
    """Sidebar: connect form when disconnected; smart views + projects when connected."""
    imperal_id = imperal_id_of(ctx)
    if not imperal_id:
        return ui.Empty(message="Sign in to use tasks.", icon="UserX")

    conn = await api_get(ctx, "/v1/connection", {"imperal_id": imperal_id}) or {}
    connected = bool(conn.get("connected")) and conn.get("status") != "error"

    if not connected:
        return _render_connect(view)

    # ── Connected state ───────────────────────────────────────────────
    children: list[Any] = [_top_actions(view)]

    if view == "new_project":
        children.append(_new_project_card())

    projects_resp = await api_get(ctx, "/v1/projects", {"imperal_id": imperal_id})
    if isinstance(projects_resp, dict) and projects_resp.get("status") == "error":
        if is_no_connection_error(projects_resp):
            return ui.Stack([
                ui.Alert(
                    title="Reconnect required",
                    message="Your Vikunja token is no longer accepted. Reconnect below to restore access.",
                    type="warning",
                ),
                _render_connect(view),
            ], direction="v", gap=3)
        children.append(ui.Alert(
            title="Couldn't load projects",
            message=str(projects_resp.get("detail") or "Vikunja bridge returned an error."),
            type="error",
        ))
        children.append(ui.Button(
            "Retry",
            icon="RefreshCw",
            variant="secondary",
            size="sm",
            on_click=ui.Call("__panel__sidebar", view="main"),
        ))
        projects: list[dict] = []
    else:
        projects = projects_resp if isinstance(projects_resp, list) else []

    notif_resp = await api_get(ctx, "/v1/notifications/status", {"imperal_id": imperal_id})
    notifications_enabled = bool(isinstance(notif_resp, dict) and notif_resp.get("enabled"))

    children.append(_smart_views_card())
    children.append(_projects_card(projects, active_project_id))
    children.append(_footer(conn, notifications_enabled=notifications_enabled))

    return ui.Stack(children=children, direction="v", gap=3)


# ─── Disconnected / Connect UX ─────────────────────────────────────────── #

def _render_connect(view: str = "main") -> Any:
    use_pat = view == "connect_pat"

    if use_pat:
        form = ui.Form(
            action="connect_vikunja_with_pat",
            submit_label="Connect with token",
            defaults={},
            children=[
                ui.Text("Vikunja URL *", variant="caption"),
                ui.Input(placeholder="https://vikunja.example.com", param_name="base_url"),
                ui.Text("Personal Access Token *", variant="caption"),
                ui.Password(placeholder="Paste token from Settings → API tokens", param_name="pat"),
            ],
        )
        switch_btn = ui.Button(
            "Use Username & Password instead",
            icon="User",
            variant="ghost",
            size="sm",
            on_click=ui.Call("__panel__sidebar", view="main"),
        )
    else:
        form = ui.Form(
            action="connect_vikunja",
            submit_label="Connect Vikunja",
            defaults={},
            children=[
                ui.Text("Vikunja URL *", variant="caption"),
                ui.Input(placeholder="https://vikunja.example.com", param_name="base_url"),
                ui.Text("Username *", variant="caption"),
                ui.Input(placeholder="Your Vikunja username", param_name="username"),
                ui.Text("Password *", variant="caption"),
                ui.Password(placeholder="Used once to mint an API token", param_name="password"),
            ],
        )
        switch_btn = ui.Button(
            "Have an API token? Connect with PAT",
            icon="Key",
            variant="ghost",
            size="sm",
            on_click=ui.Call("__panel__sidebar", view="connect_pat"),
        )

    return ui.Stack([
        ui.Alert(
            title="Connect your Vikunja",
            message=(
                "Tasks connects directly to your own Vikunja instance. "
                "Your password is used once to mint an API token and never stored."
            ),
            type="info",
        ),
        ui.Card(
            title="API Token Sign-In" if use_pat else "Sign In to Vikunja",
            content=ui.Stack([form, switch_btn], direction="v", gap=2),
        ),
        ui.Card(
            title="New to Vikunja?",
            content=ui.Stack([
                ui.Text("Host your own instance or try Vikunja Cloud:", variant="caption"),
                ui.Link(label="Vikunja Cloud (vikunja.cloud)", href="https://vikunja.cloud"),
                ui.Link(label="Self-hosting docs (vikunja.io)", href="https://vikunja.io/docs/installing/"),
            ], direction="v", gap=1),
        ),
    ], direction="v", gap=3)


# ─── Connected helpers ─────────────────────────────────────────────────── #

def _top_actions(view: str) -> Any:
    is_new_proj = view == "new_project"
    return ui.Stack([
        ui.Button(
            "+ Task",
            icon="Plus",
            variant="primary",
            size="sm",
            on_click=ui.Call("__panel__editor", note_id="new", mode="new", project_id=""),
        ),
        ui.Button(
            "Cancel" if is_new_proj else "+ Project",
            icon="X" if is_new_proj else "FolderPlus",
            variant="ghost" if is_new_proj else "secondary",
            size="sm",
            on_click=ui.Call("__panel__sidebar", view="main" if is_new_proj else "new_project"),
        ),
    ], direction="h", gap=2, wrap=True, sticky=True)


def _new_project_card() -> Any:
    return ui.Card(
        title="New Project",
        content=ui.Form(
            action="create_project",
            submit_label="Create project",
            defaults={},
            children=[
                ui.Text("Project title *", variant="caption"),
                ui.Input(placeholder="e.g. Product Launch", param_name="title"),
                ui.Text("Description", variant="caption"),
                ui.Input(placeholder="Optional short description", param_name="description"),
            ],
        ),
    )


def _smart_views_card() -> Any:
    items = [
        ui.ListItem(
            id="view_today",
            title="Today",
            subtitle="Due before midnight",
            icon="Sun",
            on_click=ui.Call(
                "__panel__editor",
                note_id="today",
                view="today",
                task_id="",
                mode="",
                project_id="",
                bucket_id="",
            ),
        ),
        ui.ListItem(
            id="view_upcoming",
            title="Upcoming (7d)",
            subtitle="Next 7 days",
            icon="Calendar",
            on_click=ui.Call(
                "__panel__editor",
                note_id="upcoming",
                view="upcoming",
                task_id="",
                mode="",
                project_id="",
                bucket_id="",
            ),
        ),
        ui.ListItem(
            id="view_overdue",
            title="Overdue",
            subtitle="Past due date",
            icon="AlertTriangle",
            badge=ui.Badge(label="Attention", color="red"),
            on_click=ui.Call(
                "__panel__editor",
                note_id="overdue",
                view="overdue",
                task_id="",
                mode="",
                project_id="",
                bucket_id="",
            ),
        ),
    ]
    return ui.Card(title="Views", content=ui.List(items=items))


def _projects_card(projects: list[dict], active_project_id: str) -> Any:
    active = [p for p in projects if not p.get("is_archived", False)]
    if not active:
        return ui.Card(
            title="Projects",
            content=ui.Empty(
                message="No projects yet — create your first one above.",
                icon="Folder",
            ),
        )
    items = []
    for p in active:
        pid = p["id"]
        title = p.get("title", f"#{pid}")
        items.append(ui.ListItem(
            id=f"project_{pid}",
            title=title,
            icon="Folder",
            selected=str(pid) == active_project_id,
            on_click=ui.Call(
                "__panel__editor",
                note_id=str(pid),
                project_id=str(pid),
                task_id="",
                mode="",
                bucket_id="",
                view="",
            ),
        ))
    return ui.Card(
        title=f"Projects ({len(active)})",
        content=ui.List(items=items, searchable=len(active) > 5),
    )


def _footer(conn: dict, notifications_enabled: bool = False) -> Any:
    base = conn.get("base_url") or "?"
    user = conn.get("username") or "?"
    host = base.replace("https://", "").replace("http://", "").rstrip("/")
    notif_button = (
        ui.Button(
            "Alerts: On",
            icon="BellRing",
            variant="secondary",
            size="sm",
            on_click=ui.Call("disable_task_notifications"),
        )
        if notifications_enabled else
        ui.Button(
            "Alerts: Off",
            icon="BellOff",
            variant="ghost",
            size="sm",
            on_click=ui.Call("enable_task_notifications"),
        )
    )
    return ui.Card(
        content=ui.Stack([
            ui.Stack([
                ui.Badge(label=user, color="green"),
                ui.Text(host, variant="caption"),
            ], direction="h", gap=2, align="center", wrap=True),
            ui.Stack([
                notif_button,
                ui.Button(
                    "Disconnect",
                    icon="LogOut",
                    variant="ghost",
                    size="sm",
                    on_click=ui.Call("disconnect_vikunja"),
                ),
            ], direction="h", gap=1, wrap=True),
        ], direction="v", gap=2),
    )
