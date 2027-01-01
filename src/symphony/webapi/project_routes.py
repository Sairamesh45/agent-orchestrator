"""Routes: project registry."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from aiohttp import web

from ..artifacts import ArtifactStore
from ..errors import SymphonyError
from ..issue import Issue, registration_order_key
from ..logging import get_logger
from ..projects import (
    Project,
    ProjectError,
    ProjectRegistry,
    ProjectTargetExpectation,
    canonical_project_repo,
)
from ..skills import normalize_skill_names
from ..stats import stats_store_for
from ..trackers.file import FileBoardTracker, parse_ticket_file
from ..trackers.validate import validate_ticket_dependencies
from ..workflow import WorkflowState, selectable_agent_kinds
from .attachments import (
    delete_attachment,
    list_attachments,
    resolve_attachment,
    save_attachments,
)
from .context import _Ctx
from .payloads import _columns_payload, _issue_card, _json_safe
from .security import (
    _LOOPBACK_BINDS,
    BIND_HOST_KEY,
    TRUSTED_ORIGINS_ENV,
    _json_error,
    _origin_is_trusted,
    _read_json,
    _request_is_loopback,
    _wrap,
)
from .validation import (
    _INLINE_ARTIFACT_TYPES,
    _artifact_json,
    _ascii_filename,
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

log = get_logger()


def _status_is_running(status: Any) -> bool:
    if isinstance(status, bool):
        return status
    if isinstance(status, dict):
        if "running" in status:
            return bool(status["running"])
        return str(status.get("state", "")).lower() == "running"
    return str(getattr(status, "state", "")).lower() == "running"


def _project_url(project: Project, status: Any | None = None) -> str:
    record = getattr(status, "record", None) if status is not None else None
    host = str(getattr(record, "host", None) or project.host)
    port = int(getattr(record, "port", None) or project.port)
    if host in {"", "0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}/"


def _create_or_adopt_registered_project(
    registry: ProjectRegistry,
    *,
    name: str,
    path: Path,
    expected_target: ProjectTargetExpectation | None = None,
    preset: str = "default",
) -> Project:
    """Keep the web boundary thin around the shared project setup service."""
    from ..projects import create_or_adopt_project, source_checkout

    return create_or_adopt_project(
        path,
        source=source_checkout(),
        registry=registry,
        name=name,
        expected_target=expected_target,
        preset=preset,
    )


def _current_project_payload(ctx: _Ctx, projects: list[Project]) -> dict[str, Any]:
    cfg = ctx.config()
    workflow = cfg.workflow_path.expanduser().resolve()
    current = next(
        (
            project
            for project in projects
            if Path(project.workflow).expanduser().resolve() == workflow
        ),
        None,
    )
    repo = (
        Path(current.git_repo).expanduser().resolve()
        if current is not None
        else canonical_project_repo(workflow.parent)
    )
    board = cfg.tracker.board_root
    return {
        "id": current.id if current is not None else None,
        "name": current.name if current is not None else repo.name,
        "repo_path": str(repo),
        "workflow_path": str(workflow),
        "board_path": str(board.expanduser().resolve()) if board is not None else None,
        "registered": current is not None,
    }


def _project_mutation_error(
    request: web.Request, *, allow_large: bool = False
) -> web.Response | None:
    """Project setup can write arbitrary paths, so it is loopback-only."""
    bind = str(request.app.get(BIND_HOST_KEY) or "127.0.0.1").lower()
    if bind not in _LOOPBACK_BINDS:
        return _json_error(
            403, "project_mutation_forbidden", "project management is loopback-only"
        )
    if request.remote is None or not _request_is_loopback(request):
        return _json_error(
            403, "project_mutation_forbidden", "project management is loopback-only"
        )
    origin = request.headers.get("Origin")
    if not _origin_is_trusted(request, origin or ""):
        return _json_error(
            403,
            "forbidden_origin",
            f"origin {origin!r} may not manage projects; set "
            f"{TRUSTED_ORIGINS_ENV}={origin} if you front this board with a "
            "reverse proxy or tunnel",
        )
    if (
        not allow_large
        and request.content_length is not None
        and request.content_length > 16_384
    ):
        return _json_error(413, "request_too_large", "project request is too large")
    return None


def _register_project_routes(app: web.Application, ctx: _Ctx) -> None:
    registry = ProjectRegistry()

    async def handle_projects(_request: web.Request) -> web.Response:
        try:
            projects = await asyncio.to_thread(registry.list)
            statuses = await asyncio.gather(
                *(
                    asyncio.to_thread(registry.status, project.id)
                    for project in projects
                ),
                return_exceptions=True,
            )
        except ProjectError as exc:
            return _json_error(409, "project_registry_error", str(exc))
        current = await asyncio.to_thread(_current_project_payload, ctx, projects)
        payload = []
        for project, status in zip(projects, statuses, strict=True):
            status_error = isinstance(status, BaseException)
            running = False if status_error else _status_is_running(status)
            payload.append(
                {
                    "id": project.id,
                    "name": project.name,
                    "repo_path": str(Path(project.git_repo).expanduser().resolve()),
                    "workflow_path": str(Path(project.workflow).expanduser().resolve()),
                    "host": project.host,
                    "port": project.port,
                    "running": running,
                    "status_error": "status unavailable" if status_error else None,
                    "current": project.id == current["id"],
                    "url": _project_url(project, None if status_error else status),
                }
            )
        return web.json_response({"projects": payload, "current": current})

    async def handle_current(_request: web.Request) -> web.Response:
        try:
            projects = await asyncio.to_thread(registry.list)
        except ProjectError as exc:
            return _json_error(409, "project_registry_error", str(exc))
        current = await asyncio.to_thread(_current_project_payload, ctx, projects)
        return web.json_response({"current": current})

    async def handle_create(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied
        body = await _read_json(request)
        name = body.get("name")
        raw_path = body.get("path")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            return _json_error(
                400, "invalid_project_name", "name must be 1-100 characters"
            )
        if (
            not isinstance(raw_path, str)
            or not raw_path.strip()
            or len(raw_path) > 4096
        ):
            return _json_error(
                400, "invalid_project_path", "path must be 1-4096 characters"
            )
        try:
            project = await asyncio.to_thread(
                _create_or_adopt_registered_project,
                registry,
                name=name.strip(),
                path=Path(raw_path).expanduser(),
            )
        except ProjectError as exc:
            return _json_error(409, "project_setup_failed", str(exc))
        return web.json_response(
            {
                "project": {
                    "id": project.id,
                    "name": project.name,
                    "repo_path": str(Path(project.git_repo).expanduser().resolve()),
                    "workflow_path": str(Path(project.workflow).expanduser().resolve()),
                    "url": _project_url(project),
                }
            },
            status=201,
        )

    async def handle_open(request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return _json_error(
                415, "unsupported_media_type", "mutations require application/json"
            )
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        try:
            project = await asyncio.to_thread(registry.get, project_id)
            status = await asyncio.to_thread(registry.status, project_id)
            if not _status_is_running(status):
                result = await asyncio.to_thread(registry.start, project_id)
                if isinstance(result, int) and result != 0:
                    raise ProjectError(
                        f"could not start {project.name!r}; run "
                        f"`symphony service status {project.workflow}` and inspect "
                        "the service log, then retry"
                    )
                status = await asyncio.to_thread(registry.status, project_id)
            if not _status_is_running(status):
                raise ProjectError(
                    f"{project.name!r} did not report running; run "
                    f"`symphony service status {project.workflow}` and inspect "
                    "the service log, then retry"
                )
        except ProjectError as exc:
            missing = str(exc).startswith("unknown project ")
            return _json_error(
                404 if missing else 409,
                "project_not_found" if missing else "project_open_failed",
                str(exc),
            )
        except Exception as exc:
            log.warning("project_open_failed", project_id=project_id, error=str(exc))
            return _json_error(409, "project_open_failed", "could not open project")
        return web.json_response(
            {
                "project_id": project.id,
                "running": True,
                "url": _project_url(project, status),
            }
        )

    async def handle_browse_folder(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied

        def _pick_folder() -> str | None:
            import subprocess

            if sys.platform == "win32":
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms;"
                    "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
                    "$d.Description = 'Select project folder';"
                    "$d.ShowNewFolderButton = $true;"
                    "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
                )
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-STA", "-Command", ps],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                picked = (res.stdout or "").strip()
                return picked or None
            if sys.platform == "darwin":
                res = subprocess.run(
                    [
                        "osascript",
                        "-e",
                        'POSIX path of (choose folder with prompt "Select project folder")',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                picked = (res.stdout or "").strip()
                return picked or None
            res = subprocess.run(
                ["zenity", "--file-selection", "--directory", "--title=Select project folder"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            picked = (res.stdout or "").strip()
            return picked or None

        try:
            picked = await asyncio.to_thread(_pick_folder)
        except Exception as exc:
            return _json_error(409, "browse_failed", f"folder picker unavailable: {exc}")
        if not picked:
            return web.json_response({"cancelled": True, "path": None})
        return web.json_response({"cancelled": False, "path": picked})

    async def handle_project_create_issue(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request, allow_large=True)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        try:
            project = await asyncio.to_thread(registry.get, project_id)
        except ProjectError as exc:
            return _json_error(404, "project_not_found", str(exc))

        wf_path = Path(project.workflow).expanduser().resolve()
        wf_state = WorkflowState(wf_path)
        cfg, err = await asyncio.to_thread(wf_state.reload)
        if cfg is None:
            return _json_error(400, "workflow_invalid", f"could not load workflow: {err}")
        if cfg.tracker.kind != "file":
            return _json_error(
                400,
                "unsupported_tracker",
                f"project {project.name!r} does not use a file board",
            )
        tracker = FileBoardTracker(cfg.tracker)
        body = await _read_json(request)
        title = _check_title(body.get("title"))
        state = (
            _check_state(cfg, body.get("state"))
            if body.get("state")
            else (cfg.tracker.active_states[0] if cfg.tracker.active_states else "Todo")
        )
        blocked_by = _check_blocked_by(body.get("blocked_by"))
        fields = {
            "title": title,
            "state": state,
            "priority": _check_priority(body.get("priority")),
            "labels": _check_labels(body.get("labels")),
            "description": _check_description(body.get("description")),
            "agent_kind": _check_agent_kind(body.get("agent_kind"), cfg) or None,
            "skills": list(normalize_skill_names(body.get("skills") or [])),
            "blocked_by": blocked_by or None,
            "request": _check_request(body.get("request")) or None,
        }

        def _validate(issues: list[Issue], resolved: str) -> None:
            validate_ticket_dependencies(
                issues, identifier=resolved, blocked_by=blocked_by, new_ticket=True
            )

        identifier, ticket_path = await asyncio.to_thread(
            lambda: tracker.create_validated(
                identifier=None, prefix="TASK", validate=_validate, **fields
            )
        )
        await asyncio.to_thread(
            stats_store_for(wf_path.parent / ".symphony" / "stats.jsonl").record_transition,
            issue=identifier,
            from_state="",
            to_state=state.lower(),
        )
        files = body.get("files")
        saved_attachments: list[dict[str, Any]] = []
        if isinstance(files, list) and files:
            saved_attachments = await asyncio.to_thread(
                save_attachments, wf_path.parent, identifier, files
            )
            if saved_attachments:
                def _append_note() -> None:
                    _, cur_body = parse_ticket_file(ticket_path)
                    lines = [
                        f"- `{s['name']}` (`.symphony/attachments/{identifier}/files/{s['name']}`)"
                        for s in saved_attachments
                    ]
                    new_body = (
                        (cur_body.rstrip() + "\n\n" if cur_body.strip() else "")
                        + "## Attachments\n"
                        + "\n".join(lines)
                    )
                    tracker.update_fields(identifier, description=new_body)

                await asyncio.to_thread(_append_note)

        return web.json_response(
            {
                "identifier": identifier,
                "state": state,
                "project_id": project.id,
                "project_name": project.name,
                "project_url": _project_url(project),
                "attachments": saved_attachments,
            },
            status=201,
        )

    async def _load_project_tracker(project_id: str):
        try:
            project = await asyncio.to_thread(registry.get, project_id)
        except ProjectError as exc:
            return None, None, None, _json_error(404, "project_not_found", str(exc))
        wf_path = Path(project.workflow).expanduser().resolve()
        wf_state = WorkflowState(wf_path)
        cfg, err = await asyncio.to_thread(wf_state.reload)
        if cfg is None:
            return (
                None,
                None,
                None,
                _json_error(400, "workflow_invalid", f"could not load workflow: {err}"),
            )
        return project, wf_path, cfg, None

    async def _fetch_project_live(
        project_url: str, running: bool, identifier: str | None = None
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        if not running:
            return {}, [], None
        import httpx

        base = project_url.rstrip("/")
        live: dict[str, Any] = {}
        runs: list[dict[str, Any]] = []
        scheduling: dict[str, Any] | None = None
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                state_resp = await client.get(f"{base}/api/v1/state")
                if state_resp.status_code == 200:
                    snap = state_resp.json()
                    for row in snap.get("running", []) or []:
                        ident = row.get("issue_identifier")
                        if ident:
                            live[ident] = {"status": "running", **row}
                    for row in snap.get("retrying", []) or []:
                        ident = row.get("issue_identifier") or row.get("identifier")
                        if ident and ident not in live:
                            live[ident] = {"status": "retrying", **row}
                if identifier:
                    runs_resp = await client.get(
                        f"{base}/api/v1/runs",
                        params={"issue": identifier, "limit": 5},
                    )
                    if runs_resp.status_code == 200:
                        runs = runs_resp.json().get("runs", []) or []
                    det_resp = await client.get(f"{base}/api/v1/issues/{identifier}")
                    if det_resp.status_code == 200:
                        scheduling = det_resp.json().get("scheduling")
        except Exception:
            pass
        return live, runs, scheduling

    async def handle_project_board(request: web.Request) -> web.Response:
        project_id = request.match_info["project_id"]
        project, wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert project is not None and wf_path is not None and cfg is not None
        status = await asyncio.to_thread(registry.status, project.id)
        running = _status_is_running(status)
        proj_url = _project_url(project, status)
        live_by_id, _runs, _sched = await _fetch_project_live(proj_url, running)
        issues: list[dict[str, Any]] = []
        read_only = cfg.tracker.kind != "file"
        if not read_only:
            tracker = FileBoardTracker(cfg.tracker)
            all_states = list(_valid_states(cfg).values())
            fetched = await asyncio.to_thread(
                tracker.fetch_issues_by_states, all_states
            )
            issues = [
                _issue_card(i)
                for i in sorted(fetched, key=registration_order_key)
            ]
        return web.json_response(
            {
                "board": {
                    "project_id": project.id,
                    "name": project.name,
                    "repo_path": str(Path(project.git_repo).expanduser().resolve()),
                    "tracker_kind": cfg.tracker.kind,
                    "read_only": read_only,
                    "default_agent_kind": cfg.agent.kind,
                    "agent_kinds": sorted(selectable_agent_kinds(cfg.agent.profiles)),
                    "running": running,
                    "url": proj_url,
                },
                "columns": _columns_payload(cfg),
                "issues": issues,
                "live": live_by_id,
            }
        )

    async def handle_project_issue_detail(request: web.Request) -> web.Response:
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        project, wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert project is not None and wf_path is not None and cfg is not None
        status = await asyncio.to_thread(registry.status, project.id)
        running = _status_is_running(status)
        proj_url = _project_url(project, status)
        tracker = FileBoardTracker(cfg.tracker)
        path = await asyncio.to_thread(tracker.find_path, identifier)
        if path is None:
            return _json_error(404, "issue_not_found", f"unknown issue {identifier}")
        front, body_text = await asyncio.to_thread(parse_ticket_file, path)
        issue = await asyncio.to_thread(tracker.fetch_issue_full_by_id, identifier)
        card = _issue_card(issue) if issue else {"identifier": identifier}
        attachments = await asyncio.to_thread(
            list_attachments, wf_path.parent, identifier
        )
        for att in attachments:
            att["url"] = (
                f"/api/v1/projects/{project.id}/issues/{identifier}/attachments/{att['name']}"
            )
        live_by_id, runs, scheduling = await _fetch_project_live(proj_url, running, identifier)
        artifacts: list[dict[str, Any]] = []
        if cfg.artifacts.enabled:
            store = ArtifactStore(wf_path.parent / ".symphony" / "artifacts")
            for rec in await asyncio.to_thread(store.list_for, identifier):
                item = _artifact_json(identifier, rec)
                item["url"] = (
                    f"/api/v1/projects/{project.id}/issues/{identifier}/artifacts/{rec.name}"
                )
                artifacts.append(item)
        return web.json_response(
            {
                **card,
                "project_id": project.id,
                "project_name": project.name,
                "description": body_text,
                "frontmatter": _json_safe(front),
                "live": live_by_id.get(identifier),
                "runs": runs,
                "scheduling": scheduling or {"available": False, "stale": False, "node": None},
                "budgets": {"available": False, "items": []},
                "artifacts": artifacts,
                "attachments": attachments,
            }
        )

    async def handle_project_issue_patch(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        project, wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert project is not None and wf_path is not None and cfg is not None
        tracker = FileBoardTracker(cfg.tracker)
        if await asyncio.to_thread(tracker.find_path, identifier) is None:
            return _json_error(404, "issue_not_found", f"unknown issue {identifier}")
        body = await _read_json(request)
        fields: dict[str, Any] = {}
        if "state" in body:
            fields["state"] = _check_state(cfg, body.get("state"))
        if "title" in body:
            fields["title"] = _check_title(body.get("title"))
        if "description" in body:
            fields["description"] = _check_description(body.get("description"))
        if "priority" in body:
            fields["priority"] = _check_priority(body.get("priority"))
        if "labels" in body:
            fields["labels"] = _check_labels(body.get("labels"))
        if fields:
            await asyncio.to_thread(lambda: tracker.update_fields(identifier, **fields))
        return web.json_response({"identifier": identifier, **fields})

    async def handle_project_issue_attachment_upload(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request, allow_large=True)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        project, wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert project is not None and wf_path is not None and cfg is not None
        tracker = FileBoardTracker(cfg.tracker)
        path = await asyncio.to_thread(tracker.find_path, identifier)
        if path is None:
            return _json_error(404, "issue_not_found", f"unknown issue {identifier}")
        body = await _read_json(request)
        saved = await asyncio.to_thread(
            save_attachments, wf_path.parent, identifier, body.get("files")
        )
        for att in saved:
            att["url"] = (
                f"/api/v1/projects/{project.id}/issues/{identifier}/attachments/{att['name']}"
            )
        if saved:
            def _append_note() -> None:
                _, cur_body = parse_ticket_file(path)
                lines = [
                    f"- `{s['name']}` (`.symphony/attachments/{identifier}/files/{s['name']}`)"
                    for s in saved
                    if s["name"] not in cur_body
                ]
                if lines:
                    suffix = "\n".join(lines)
                    new_body = (
                        cur_body.rstrip() + "\n" + suffix
                        if "## Attachments" in cur_body
                        else (cur_body.rstrip() + "\n\n" if cur_body.strip() else "")
                        + "## Attachments\n"
                        + suffix
                    )
                    tracker.update_fields(identifier, description=new_body)

            await asyncio.to_thread(_append_note)
        return web.json_response({"attachments": saved}, status=201)

    async def handle_project_issue_attachment_file(
        request: web.Request,
    ) -> web.StreamResponse:
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        name = request.match_info["name"]
        project, wf_path, _cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert wf_path is not None
        resolved = await asyncio.to_thread(
            resolve_attachment, wf_path.parent, identifier, name
        )
        if resolved is None:
            return _json_error(404, "attachment_not_found", f"unknown attachment {name}")
        file_path, record = resolved
        ct = str(record.get("content_type") or "application/octet-stream")
        inline = ct in _INLINE_ARTIFACT_TYPES or ct == "application/pdf"
        disposition = "inline" if inline else "attachment"
        return web.FileResponse(
            file_path,
            headers={
                "Content-Type": ct,
                "Content-Disposition": f'{disposition}; filename="{_ascii_filename(name)}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; sandbox allow-downloads",
                "X-Frame-Options": "DENY",
            },
        )

    async def handle_project_issue_attachment_delete(
        request: web.Request,
    ) -> web.Response:
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        name = request.match_info["name"]
        project, wf_path, _cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert wf_path is not None
        deleted = await asyncio.to_thread(
            delete_attachment, wf_path.parent, identifier, name
        )
        if not deleted:
            return _json_error(404, "attachment_not_found", f"unknown attachment {name}")
        return web.json_response({"deleted": True, "name": name})

    async def handle_project_issue_delete(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        project, wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert project is not None and wf_path is not None and cfg is not None
        tracker = FileBoardTracker(cfg.tracker)
        try:
            await asyncio.to_thread(tracker.delete, identifier)
        except SymphonyError:
            return _json_error(404, "issue_not_found", f"unknown issue {identifier}")
        return web.json_response({"identifier": identifier, "deleted": True})

    async def handle_project_issue_artifact_file(
        request: web.Request,
    ) -> web.StreamResponse:
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        name = request.match_info["name"]
        project, wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert wf_path is not None and cfg is not None
        if not cfg.artifacts.enabled:
            return _json_error(404, "artifacts_disabled", "artifacts are disabled")
        store = ArtifactStore(wf_path.parent / ".symphony" / "artifacts")
        record = await asyncio.to_thread(store.record_for, identifier, name)
        path = (
            await asyncio.to_thread(store.resolve_file, identifier, name)
            if record is not None
            else None
        )
        if path is None or record is None:
            return _json_error(
                404, "artifact_not_found", f"unknown artifact {name} on {identifier}"
            )
        inline = record.content_type in _INLINE_ARTIFACT_TYPES
        disposition = "inline" if inline else "attachment"
        return web.FileResponse(
            path,
            headers={
                "Content-Type": record.content_type,
                "Content-Disposition": f'{disposition}; filename="{_ascii_filename(name)}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; sandbox allow-downloads",
                "X-Frame-Options": "DENY",
            },
        )

    async def handle_project_issue_action(request: web.Request) -> web.Response:
        denied = _project_mutation_error(request)
        if denied is not None:
            return denied
        project_id = request.match_info["project_id"]
        identifier = _check_identifier(request.match_info["identifier"])
        action = request.match_info["action"]
        if action not in {"pause", "resume", "confirm-done"}:
            return _json_error(400, "invalid_action", f"unsupported action {action}")
        project, _wf_path, cfg, err_resp = await _load_project_tracker(project_id)
        if err_resp is not None:
            return err_resp
        assert project is not None and cfg is not None
        status = await asyncio.to_thread(registry.status, project.id)
        if not _status_is_running(status):
            return _json_error(409, "project_not_running", "project orchestrator is not running")

        if action == "resume" and cfg.tracker.kind == "file":
            tracker = FileBoardTracker(cfg.tracker)
            issue = await asyncio.to_thread(tracker.fetch_issue_full_by_id, identifier)
            if issue is not None and issue.state.strip().lower() in {"blocked", "failed"}:
                target_state = (
                    "In Progress"
                    if "In Progress" in cfg.tracker.active_states
                    else (cfg.tracker.active_states[0] if cfg.tracker.active_states else "Todo")
                )
                await asyncio.to_thread(tracker.transition, identifier, target_state)

        import httpx

        base = _project_url(project, status).rstrip("/")
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{base}/api/v1/{identifier}/{action}", json={}
            )
            if action == "resume":
                await client.post(f"{base}/api/v1/refresh", json={})
                if resp.status_code == 404:
                    return web.json_response(
                        {"issue_identifier": identifier, "resumed": True}
                    )
            try:
                data = resp.json()
            except Exception:
                data = {}
            return web.json_response(data, status=resp.status_code)

    app.router.add_get("/api/v1/projects", _wrap(handle_projects))
    app.router.add_get("/api/v1/projects/current", _wrap(handle_current))
    app.router.add_post("/api/v1/projects", _wrap(handle_create))
    app.router.add_post("/api/v1/projects/browse-folder", _wrap(handle_browse_folder))
    app.router.add_post("/api/v1/projects/{project_id}/open", _wrap(handle_open))
    app.router.add_get("/api/v1/projects/{project_id}/board", _wrap(handle_project_board))
    app.router.add_post(
        "/api/v1/projects/{project_id}/issues", _wrap(handle_project_create_issue)
    )
    app.router.add_get(
        "/api/v1/projects/{project_id}/issues/{identifier}",
        _wrap(handle_project_issue_detail),
    )
    app.router.add_patch(
        "/api/v1/projects/{project_id}/issues/{identifier}",
        _wrap(handle_project_issue_patch),
    )
    app.router.add_delete(
        "/api/v1/projects/{project_id}/issues/{identifier}",
        _wrap(handle_project_issue_delete),
    )
    app.router.add_post(
        "/api/v1/projects/{project_id}/issues/{identifier}/{action}",
        _wrap(handle_project_issue_action),
    )
    app.router.add_post(
        "/api/v1/projects/{project_id}/issues/{identifier}/attachments",
        _wrap(handle_project_issue_attachment_upload),
    )
    app.router.add_get(
        "/api/v1/projects/{project_id}/issues/{identifier}/attachments/{name}",
        _wrap(handle_project_issue_attachment_file),
    )
    app.router.add_delete(
        "/api/v1/projects/{project_id}/issues/{identifier}/attachments/{name}",
        _wrap(handle_project_issue_attachment_delete),
    )
    app.router.add_get(
        "/api/v1/projects/{project_id}/issues/{identifier}/artifacts/{name}",
        _wrap(handle_project_issue_artifact_file),
    )
