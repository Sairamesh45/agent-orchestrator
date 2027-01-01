"""Routes: personal To-Do workspace (projects, items, subtasks, board sync)."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timezone
from functools import partial
from typing import Any

from aiohttp import web

from ..issue import Issue
from ..orchestrator import Orchestrator
from ..orchestrator.run_registry import RunRegistry, registry_path_for_workflow
from ..skills import normalize_skill_names
from ..trackers.file import FileBoardTracker
from ..trackers.validate import validate_ticket_dependencies
from ..workflow.mutate import WorkflowMutationError
from .context import _Ctx
from .payloads import _live_by_identifier
from .security import _json_error, _read_json, _wrap
from .validation import (
    _check_agent_kind,
    _check_blocked_by,
    _check_description,
    _check_identifier,
    _check_labels,
    _check_priority,
    _check_request,
    _check_state,
    _check_title,
    _valid_states,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _check_id(raw: str, kind: str = "id") -> str:
    val = (raw or "").strip()
    if not _ID_RE.fullmatch(val):
        raise WorkflowMutationError(f"invalid {kind}")
    return val


def _check_due_date(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise WorkflowMutationError("due_date must be a YYYY-MM-DD string")
    val = raw.strip()
    if not val:
        return None
    if not _DATE_RE.fullmatch(val):
        raise WorkflowMutationError("due_date must be in YYYY-MM-DD format")
    try:
        date.fromisoformat(val)
    except ValueError as exc:
        raise WorkflowMutationError("due_date is not a valid calendar date") from exc
    return val


def _check_todo_priority(raw: Any) -> int:
    if raw is None or raw == "":
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (0, 1, 2):
        raise WorkflowMutationError("priority must be 0 (High), 1 (Medium), or 2 (Low)")
    return raw


def _compute_summary(
    projects: list[dict[str, Any]], items: list[dict[str, Any]]
) -> dict[str, Any]:
    today_str = datetime.now(timezone.utc).date().isoformat()
    total = len(items)
    completed = sum(1 for i in items if i["completed"])
    today_items = [i for i in items if i.get("due_date") == today_str]
    today_total = len(today_items)
    today_completed = sum(1 for i in today_items if i["completed"])

    by_project: dict[str, dict[str, int]] = {}
    for p in projects:
        pid = p["project_id"]
        p_items = [i for i in items if i.get("project_id") == pid]
        by_project[pid] = {
            "total": len(p_items),
            "completed": sum(1 for i in p_items if i["completed"]),
        }

    return {
        "today_date": today_str,
        "total": total,
        "completed": completed,
        "percent": round((completed / total) * 100) if total else 0,
        "today_total": today_total,
        "today_completed": today_completed,
        "today_percent": (
            round((today_completed / today_total) * 100) if today_total else 0
        ),
        "by_project": by_project,
    }


def _register_todo_routes(
    app: web.Application, ctx: _Ctx, orchestrator: Orchestrator
) -> None:
    fallback_registries: dict[str, RunRegistry] = {}

    async def _cleanup_registries(_app: web.Application) -> None:
        for reg in fallback_registries.values():
            reg.close()
        fallback_registries.clear()

    app.on_cleanup.append(_cleanup_registries)

    def _registry() -> RunRegistry:
        reg = getattr(orchestrator, "_run_registry", None)
        if isinstance(reg, RunRegistry):
            return reg
        cfg = ctx.config()
        db_path = registry_path_for_workflow(cfg.workflow_path)
        key = str(db_path)
        cached = fallback_registries.get(key)
        if cached is None:
            cached = RunRegistry(db_path)
            fallback_registries[key] = cached
        return cached

    async def _sync_from_board(reg: RunRegistry) -> None:
        cfg = ctx.config()
        if cfg.tracker.kind != "file":
            return
        tracker = FileBoardTracker(cfg.tracker)
        all_states = list(_valid_states(cfg).values())
        issues = await asyncio.to_thread(tracker.fetch_issues_by_states, all_states)
        issue_states = {i.identifier: i.state for i in issues}
        live = _live_by_identifier(orchestrator)
        running_ids = {
            ident
            for ident, info in live.items()
            if isinstance(info, dict) and info.get("status") == "running"
        }
        await asyncio.to_thread(
            lambda: None
        )
        reg.sync_todo_statuses_from_board(
            issue_states,
            running_identifiers=running_ids,
        )

    async def handle_todos_list(_request: web.Request) -> web.Response:
        reg = _registry()
        await _sync_from_board(reg)
        projects = reg.list_todo_projects()
        items = reg.list_todo_items()
        summary = _compute_summary(projects, items)
        return web.json_response(
            {"projects": projects, "items": items, "summary": summary},
            headers={"Cache-Control": "no-store"},
        )

    async def handle_project_create(request: web.Request) -> web.Response:
        body = await _read_json(request)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise WorkflowMutationError("project name is required")
        description = body.get("description")
        if description is not None and not isinstance(description, str):
            raise WorkflowMutationError("description must be a string")
        color = body.get("color")
        if color is not None and not isinstance(color, str):
            raise WorkflowMutationError("color must be a string")
        reg = _registry()
        project = reg.create_todo_project(
            name=name,
            description=description or "",
            color=color or "",
        )
        return web.json_response(project, status=201)

    async def handle_project_patch(request: web.Request) -> web.Response:
        project_id = _check_id(request.match_info["project_id"], "project_id")
        body = await _read_json(request)
        kwargs: dict[str, Any] = {}
        if "name" in body:
            if not isinstance(body["name"], str) or not body["name"].strip():
                raise WorkflowMutationError("project name cannot be empty")
            kwargs["name"] = body["name"]
        if "description" in body:
            if not isinstance(body["description"], str):
                raise WorkflowMutationError("description must be a string")
            kwargs["description"] = body["description"]
        if "color" in body:
            if not isinstance(body["color"], str):
                raise WorkflowMutationError("color must be a string")
            kwargs["color"] = body["color"]
        if "collapsed" in body:
            kwargs["collapsed"] = bool(body["collapsed"])
        if "archived" in body:
            kwargs["archived"] = bool(body["archived"])
        if "sort_order" in body:
            if isinstance(body["sort_order"], bool) or not isinstance(
                body["sort_order"], int
            ):
                raise WorkflowMutationError("sort_order must be an integer")
            kwargs["sort_order"] = body["sort_order"]

        reg = _registry()
        updated = reg.update_todo_project(project_id, **kwargs)
        if updated is None:
            return _json_error(404, "project_not_found", f"unknown project {project_id}")
        return web.json_response(updated)

    async def handle_project_delete(request: web.Request) -> web.Response:
        project_id = _check_id(request.match_info["project_id"], "project_id")
        delete_items = request.query.get("delete_items", "").lower() in (
            "1",
            "true",
            "yes",
        )
        reg = _registry()
        deleted = reg.delete_todo_project(project_id, delete_items=delete_items)
        if not deleted:
            return _json_error(404, "project_not_found", f"unknown project {project_id}")
        return web.json_response({"deleted": True, "project_id": project_id})

    async def handle_todo_create(request: web.Request) -> web.Response:
        body = await _read_json(request)
        title = body.get("title")
        if not isinstance(title, str) or not title.strip():
            raise WorkflowMutationError("to-do title is required")
        description = body.get("description")
        if description is not None and not isinstance(description, str):
            raise WorkflowMutationError("description must be a string")
        instructions = body.get("execution_instructions")
        if instructions is not None and not isinstance(instructions, str):
            raise WorkflowMutationError("execution_instructions must be a string")
        project_id = body.get("project_id")
        if project_id is not None and not isinstance(project_id, str):
            raise WorkflowMutationError("project_id must be a string")
        priority = _check_todo_priority(body.get("priority"))
        due_date = _check_due_date(body.get("due_date"))

        reg = _registry()
        try:
            item = reg.create_todo_item(
                title=title,
                project_id=project_id,
                description=description or "",
                execution_instructions=instructions or "",
                priority=priority,
                due_date=due_date,
            )
        except ValueError as exc:
            raise WorkflowMutationError(str(exc)) from exc
        return web.json_response(item, status=201)

    async def handle_todo_patch(request: web.Request) -> web.Response:
        todo_id = _check_id(request.match_info["todo_id"], "todo_id")
        body = await _read_json(request)
        kwargs: dict[str, Any] = {}
        if "title" in body:
            if not isinstance(body["title"], str) or not body["title"].strip():
                raise WorkflowMutationError("to-do title cannot be empty")
            kwargs["title"] = body["title"]
        if "description" in body:
            if not isinstance(body["description"], str):
                raise WorkflowMutationError("description must be a string")
            kwargs["description"] = body["description"]
        if "execution_instructions" in body:
            if not isinstance(body["execution_instructions"], str):
                raise WorkflowMutationError("execution_instructions must be a string")
            kwargs["execution_instructions"] = body["execution_instructions"]
        if "priority" in body:
            kwargs["priority"] = _check_todo_priority(body["priority"])
        if "due_date" in body:
            due = _check_due_date(body["due_date"])
            if due is None:
                kwargs["clear_due_date"] = True
            else:
                kwargs["due_date"] = due
        if "project_id" in body:
            pid = body["project_id"]
            if pid is None or (isinstance(pid, str) and not pid.strip()):
                kwargs["clear_project"] = True
            elif isinstance(pid, str):
                kwargs["project_id"] = pid
            else:
                raise WorkflowMutationError("project_id must be a string or null")
        if "completed" in body:
            kwargs["completed"] = bool(body["completed"])
        if "sort_order" in body:
            if isinstance(body["sort_order"], bool) or not isinstance(
                body["sort_order"], int
            ):
                raise WorkflowMutationError("sort_order must be an integer")
            kwargs["sort_order"] = body["sort_order"]

        reg = _registry()
        try:
            updated = reg.update_todo_item(todo_id, **kwargs)
        except ValueError as exc:
            raise WorkflowMutationError(str(exc)) from exc
        if updated is None:
            return _json_error(404, "todo_not_found", f"unknown to-do {todo_id}")
        return web.json_response(updated)

    async def handle_todo_delete(request: web.Request) -> web.Response:
        """Delete a personal to-do without cancelling any linked Kanban execution."""
        todo_id = _check_id(request.match_info["todo_id"], "todo_id")
        reg = _registry()
        deleted = reg.delete_todo_item(todo_id)
        if not deleted:
            return _json_error(404, "todo_not_found", f"unknown to-do {todo_id}")
        return web.json_response({"deleted": True, "todo_id": todo_id})

    async def handle_todos_reorder(request: web.Request) -> web.Response:
        body = await _read_json(request)
        ordered_ids = body.get("ordered_ids")
        if not isinstance(ordered_ids, list) or not all(
            isinstance(x, str) and x.strip() for x in ordered_ids
        ):
            raise WorkflowMutationError("ordered_ids must be a list of to-do ids")
        update_project = "project_id" in body
        project_id = body.get("project_id")
        if update_project and project_id is not None and not isinstance(project_id, str):
            raise WorkflowMutationError("project_id must be a string or null")
        clean_pid = (
            project_id.strip() or None if isinstance(project_id, str) else None
        )
        reg = _registry()
        reg.reorder_todo_items(
            ordered_ids,
            project_id=clean_pid,
            update_project=update_project,
        )
        return web.json_response({"reordered": len(ordered_ids)})

    async def handle_subtask_create(request: web.Request) -> web.Response:
        todo_id = _check_id(request.match_info["todo_id"], "todo_id")
        body = await _read_json(request)
        title = body.get("title")
        if not isinstance(title, str) or not title.strip():
            raise WorkflowMutationError("subtask title is required")
        reg = _registry()
        sub = reg.create_todo_subtask(todo_id, title=title)
        if sub is None:
            return _json_error(404, "todo_not_found", f"unknown to-do {todo_id}")
        return web.json_response(sub, status=201)

    async def handle_subtask_patch(request: web.Request) -> web.Response:
        todo_id = _check_id(request.match_info["todo_id"], "todo_id")
        subtask_id = _check_id(request.match_info["subtask_id"], "subtask_id")
        body = await _read_json(request)
        kwargs: dict[str, Any] = {}
        if "title" in body:
            if not isinstance(body["title"], str) or not body["title"].strip():
                raise WorkflowMutationError("subtask title cannot be empty")
            kwargs["title"] = body["title"]
        if "completed" in body:
            kwargs["completed"] = bool(body["completed"])
        if "sort_order" in body:
            if isinstance(body["sort_order"], bool) or not isinstance(
                body["sort_order"], int
            ):
                raise WorkflowMutationError("sort_order must be an integer")
            kwargs["sort_order"] = body["sort_order"]
        reg = _registry()
        sub = reg.update_todo_subtask(todo_id, subtask_id, **kwargs)
        if sub is None:
            return _json_error(
                404, "subtask_not_found", f"unknown subtask {subtask_id}"
            )
        return web.json_response(sub)

    async def handle_subtask_delete(request: web.Request) -> web.Response:
        todo_id = _check_id(request.match_info["todo_id"], "todo_id")
        subtask_id = _check_id(request.match_info["subtask_id"], "subtask_id")
        reg = _registry()
        deleted = reg.delete_todo_subtask(todo_id, subtask_id)
        if not deleted:
            return _json_error(
                404, "subtask_not_found", f"unknown subtask {subtask_id}"
            )
        return web.json_response({"deleted": True, "subtask_id": subtask_id})

    async def handle_send_to_board(request: web.Request) -> web.Response:
        """Submit a to-do through Symphony's standard issue creation pipeline."""
        todo_id = _check_id(request.match_info["todo_id"], "todo_id")
        body = await _read_json(request) if request.body_exists else {}
        if body and not isinstance(body, dict):
            raise WorkflowMutationError("request body must be an object")
        body = body or {}

        raw_idem = body.get("idempotency_key")
        idempotency_key: str | None = None
        if raw_idem is not None:
            if not isinstance(raw_idem, str) or not raw_idem.strip():
                raise WorkflowMutationError("idempotency_key must be a non-empty string")
            idempotency_key = raw_idem.strip()[:128]

        reg = _registry()
        if idempotency_key is not None:
            existing_idem = reg.get_todo_by_idempotency_key(idempotency_key)
            if existing_idem is not None and existing_idem.get("linked_issue_id"):
                return web.json_response(
                    {
                        "todo": existing_idem,
                        "issue": {
                            "identifier": existing_idem["linked_issue_id"],
                            "state": existing_idem["linked_issue_state"],
                        },
                        "idempotent": True,
                    },
                    status=200,
                )

        todo = reg.get_todo_item(todo_id)
        if todo is None:
            return _json_error(404, "todo_not_found", f"unknown to-do {todo_id}")
        if todo.get("linked_issue_id"):
            return _json_error(
                409,
                "already_sent_to_board",
                f"To-do is already linked to Kanban task {todo['linked_issue_id']}",
            )

        cfg = ctx.config()
        tracker = ctx.file_tracker()
        title = _check_title(body.get("title") if "title" in body else todo["title"])

        if "description" in body:
            description = _check_description(body.get("description"))
        else:
            parts = []
            if todo.get("description"):
                parts.append(todo["description"].strip())
            if todo.get("execution_instructions"):
                parts.append(
                    "## Execution Instructions\n"
                    + todo["execution_instructions"].strip()
                )
            description = _check_description("\n\n".join(parts))

        state = (
            _check_state(cfg, body.get("state"))
            if body.get("state")
            else (cfg.tracker.active_states[0] if cfg.tracker.active_states else "Todo")
        )
        priority = (
            _check_priority(body.get("priority"))
            if "priority" in body
            else todo.get("priority", 1)
        )
        blocked_by = _check_blocked_by(body.get("blocked_by"))
        fields = {
            "title": title,
            "state": state,
            "priority": priority,
            "labels": _check_labels(body.get("labels")),
            "description": description,
            "agent_kind": _check_agent_kind(body.get("agent_kind"), cfg) or None,
            "skills": list(normalize_skill_names(body.get("skills") or [])),
            "blocked_by": blocked_by or None,
            "request": _check_request(body.get("request")) or None,
        }

        def _validate(issues: list[Issue], resolved: str) -> None:
            validate_ticket_dependencies(
                issues,
                identifier=resolved,
                blocked_by=blocked_by,
                new_ticket=True,
            )

        raw_identifier = body.get("identifier")
        prefix = "TASK"
        identifier_arg: str | None = None
        if raw_identifier:
            if not isinstance(raw_identifier, str):
                raise WorkflowMutationError("identifier must be a string")
            identifier_arg = _check_identifier(raw_identifier)
        else:
            prefix_raw = body.get("prefix")
            prefix = (
                prefix_raw.strip().upper()
                if isinstance(prefix_raw, str) and prefix_raw.strip()
                else "TASK"
            )
            if not re.match(r"^[A-Za-z][A-Za-z0-9]{0,15}$", prefix):
                raise WorkflowMutationError("prefix must be 1-16 alphanumeric chars")

        identifier, _ = await asyncio.to_thread(
            partial(
                tracker.create_validated,
                identifier=identifier_arg,
                prefix=prefix,
                validate=_validate,
                **fields,
            )
        )
        await asyncio.to_thread(
            ctx.stats().record_transition,
            issue=identifier,
            from_state="",
            to_state=state.lower(),
        )
        updated_todo = reg.link_todo_to_issue(
            todo_id,
            issue_identifier=identifier,
            issue_state=state,
            idempotency_key=idempotency_key,
        )
        orchestrator.request_refresh()
        return web.json_response(
            {
                "todo": updated_todo,
                "issue": {"identifier": identifier, "state": state},
            },
            status=201,
        )

    app.router.add_get("/api/v1/todos", _wrap(handle_todos_list))
    app.router.add_post("/api/v1/todos/projects", _wrap(handle_project_create))
    app.router.add_patch(
        "/api/v1/todos/projects/{project_id}", _wrap(handle_project_patch)
    )
    app.router.add_delete(
        "/api/v1/todos/projects/{project_id}", _wrap(handle_project_delete)
    )
    app.router.add_post("/api/v1/todos", _wrap(handle_todo_create))
    app.router.add_post("/api/v1/todos/reorder", _wrap(handle_todos_reorder))
    app.router.add_patch("/api/v1/todos/{todo_id}", _wrap(handle_todo_patch))
    app.router.add_delete("/api/v1/todos/{todo_id}", _wrap(handle_todo_delete))
    app.router.add_post(
        "/api/v1/todos/{todo_id}/subtasks", _wrap(handle_subtask_create)
    )
    app.router.add_patch(
        "/api/v1/todos/{todo_id}/subtasks/{subtask_id}",
        _wrap(handle_subtask_patch),
    )
    app.router.add_delete(
        "/api/v1/todos/{todo_id}/subtasks/{subtask_id}",
        _wrap(handle_subtask_delete),
    )
    app.router.add_post(
        "/api/v1/todos/{todo_id}/send-to-board", _wrap(handle_send_to_board)
    )
