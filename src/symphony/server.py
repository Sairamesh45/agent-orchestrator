"""HTTP server: web Kanban app + JSON API.

`/` serves the built-in web board (see `webapi.py` for the REST surface:
board/issue CRUD, workflow column + prompt editing, stats). The
endpoints below predate the web app and remain for scripts and the TUI:

    GET  /api/v1/state           — runtime snapshot
    GET  /api/v1/<identifier>    — issue debug detail
    POST /api/v1/refresh         — trigger immediate poll/reconcile
    POST /api/v1/<id>/pause|resume
    POST /api/v1/<id>/recover-blocked
    POST /api/v1/<id>/skip-document  (deprecated alias: /skip-learn)
    POST /api/v1/<id>/confirm-done
"""

from __future__ import annotations

import asyncio
import json
import os
import time

from aiohttp import web

from .logging import get_logger
from .orchestrator import Orchestrator
from .webapi import (
    _LOOPBACK_BINDS,
    API_TOKEN_ENV,
    BIND_HOST_KEY,
    _configured_api_token,
    _request_is_loopback,
    register_web_routes,
)


log = get_logger()


def _error_response(status: int, code: str, message: str) -> web.Response:
    body = {"error": {"code": code, "message": message}}
    return web.json_response(body, status=status)


def build_app(orchestrator: Orchestrator) -> web.Application:
    app = web.Application(client_max_size=25 * 1024 * 1024)

    async def handle_state(_request: web.Request) -> web.Response:
        return web.json_response(orchestrator.snapshot())

    async def handle_issue(request: web.Request) -> web.Response:
        identifier = request.match_info.get("identifier", "")
        snapshot = orchestrator.issue_snapshot(identifier)
        if snapshot is None:
            return _error_response(404, "issue_not_found", f"unknown issue {identifier}")
        return web.json_response(snapshot)

    async def handle_refresh(request: web.Request) -> web.Response:
        try:
            body = await request.json() if request.body_exists else {}
        except json.JSONDecodeError:
            return _error_response(400, "invalid_json", "request body is not JSON")
        if body and not isinstance(body, dict):
            return _error_response(400, "invalid_body", "request body must be an object")
        coalesced = orchestrator.request_refresh()
        return web.json_response(
            {
                "queued": True,
                "coalesced": coalesced,
                "requested_at": _now_iso(),
                "operations": ["poll", "reconcile"],
            },
            status=202,
        )

    async def handle_pause(request: web.Request) -> web.Response:
        identifier = request.match_info.get("identifier", "")
        issue_id = orchestrator.find_running_issue_id(identifier)
        if issue_id is None:
            return _error_response(
                404, "issue_not_running", f"no running worker for {identifier}"
            )
        already = orchestrator.is_paused(issue_id)
        changed = orchestrator.pause_worker(issue_id)
        return web.json_response(
            {
                "issue_identifier": identifier,
                "issue_id": issue_id,
                "paused": True,
                "changed": changed,
                "already_paused": already,
            }
        )

    async def handle_resume(request: web.Request) -> web.Response:
        identifier = request.match_info.get("identifier", "")
        issue_id = orchestrator.find_resumable_issue_id(identifier)
        if issue_id is None:
            return _error_response(
                404,
                "issue_not_resumable",
                f"no running, retry-held, or idle paused worker for {identifier}",
            )
        changed = orchestrator.resume_worker(issue_id)
        return web.json_response(
            {
                "issue_identifier": identifier,
                "issue_id": issue_id,
                "paused": False,
                "changed": changed,
            }
        )

    async def handle_confirm_done(request: web.Request) -> web.Response:
        identifier = request.match_info.get("identifier", "")
        try:
            result = await orchestrator.confirm_done(identifier)
        except FileNotFoundError:
            return _error_response(404, "issue_not_found", f"unknown issue {identifier}")
        except ValueError as exc:
            return _error_response(409, "not_confirmable", str(exc))
        except Exception as exc:
            log.warning("confirm_done_failed", identifier=identifier, error=str(exc))
            return _error_response(500, "confirm_done_failed", str(exc))
        return web.json_response(result)

    async def handle_restore_workspace(request: web.Request) -> web.Response:
        """Deterministically restore a missing ticket worktree from its git branch."""
        import os
        import shutil
        import subprocess
        from pathlib import Path
        from .workflow.constants import SYMPHONY_BRANCH_PREFIX

        identifier = (request.match_info.get("identifier") or "").strip()
        if not identifier:
            return _error_response(400, "invalid_identifier", "missing issue identifier")
        cfg = orchestrator._workflow_state.current()
        if cfg is None or orchestrator._workspace_manager is None:
            return _error_response(503, "orchestrator_unavailable", "orchestrator not ready")
        ws_path = orchestrator._workspace_manager.path_for(identifier)
        branch = f"{SYMPHONY_BRANCH_PREFIX}{identifier}"
        wf_path = getattr(orchestrator, "_workflow_path", None)
        repo_root = Path(wf_path).resolve().parent if wf_path else Path.cwd()
        if ws_path.is_dir():
            return web.json_response(
                {
                    "identifier": identifier,
                    "branch": branch,
                    "path": str(ws_path),
                    "restored": False,
                    "status": "already_present",
                }
            )
        check = await asyncio.to_thread(
            subprocess.run,
            ["git", "rev-parse", "--verify", branch],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode != 0:
            return _error_response(
                404,
                "branch_not_found",
                f"no recoverable branch '{branch}' exists for {identifier}",
            )
        ws_path.parent.mkdir(parents=True, exist_ok=True)
        add = await asyncio.to_thread(
            subprocess.run,
            ["git", "worktree", "add", str(ws_path), branch],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if add.returncode != 0:
            return _error_response(
                409,
                "restore_workspace_failed",
                (add.stderr or add.stdout or "git worktree add failed").strip(),
            )
        board_root = cfg.tracker.board_root
        if board_root is not None and board_root.is_dir():
            link_target = ws_path / board_root.name
            try:
                if os.name == "nt":
                    if link_target.exists() and not link_target.is_junction():
                        shutil.rmtree(link_target)
                    if not link_target.exists():
                        await asyncio.to_thread(
                            subprocess.run,
                            ["cmd.exe", "/c", "mklink", "/J", str(link_target), str(board_root)],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                elif not link_target.exists():
                    link_target.symlink_to(board_root)
            except OSError:
                pass
        return web.json_response(
            {
                "identifier": identifier,
                "branch": branch,
                "path": str(ws_path),
                "restored": True,
                "status": "restored",
            }
        )

    async def handle_skip_document(request: web.Request) -> web.Response:
        identifier = request.match_info.get("identifier", "")
        changed, message = await orchestrator.skip_document(identifier)
        if not changed:
            status = 404 if message.startswith("unknown issue") else 409
            return _error_response(status, "document_skip_rejected", message)
        return web.json_response(
            {
                "issue_identifier": identifier,
                "skipped": True,
                "message": message,
            }
        )

    async def handle_recover_blocked(request: web.Request) -> web.Response:
        identifier = request.match_info.get("identifier", "")
        try:
            body = await request.json() if request.body_exists else {}
        except json.JSONDecodeError:
            return _error_response(400, "invalid_json", "request body is not JSON")
        if body and not isinstance(body, dict):
            return _error_response(400, "invalid_body", "request body must be an object")
        target_state = (
            body.get("fix_state", body.get("rca_state", body.get("target_state")))
            if isinstance(body, dict)
            else None
        )
        agent_kind = body.get("agent_kind") if isinstance(body, dict) else None
        if target_state is not None and not isinstance(target_state, str):
            return _error_response(
                400, "invalid_body", "fix_state must be a string"
            )
        if agent_kind is not None and not isinstance(agent_kind, str):
            return _error_response(400, "invalid_body", "agent_kind must be a string")
        changed, message, details = await orchestrator.recover_blocked_issue(
            identifier,
            target_state=target_state,
            agent_kind=agent_kind,
        )
        if not changed:
            status = 404 if message.startswith("unknown issue") else 409
            return _error_response(status, "blocked_recovery_rejected", message)
        return web.json_response(
            {
                "issue_identifier": identifier,
                "fix_created": True,
                # Deprecated alias retained for API compatibility.
                "rca_created": True,
                "message": message,
                **details,
            }
        )

    async def handle_method_not_allowed(request: web.Request) -> web.Response:
        return _error_response(405, "method_not_allowed", request.method)

    async def handle_debug_tasks(request: web.Request) -> web.Response:
        # Dump every live asyncio task with its suspended coroutine stack.
        # `Task.get_stack()` returns the deepest frame the task is parked
        # at — exactly what py-spy can't show us across the await boundary.
        # Live stacks and coroutine reprs can name local paths and prompt
        # text, so this stays loopback-only like the run diagnostics.
        if not _request_is_loopback(request):
            return _error_response(
                403,
                "debug_tasks_local_only",
                "task diagnostics are available only from the local machine",
            )
        out = []
        for t in asyncio.all_tasks():
            stack_frames = []
            for frame in t.get_stack():
                stack_frames.append(
                    f"{frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}"
                )
            out.append(
                {
                    "name": t.get_name(),
                    "done": t.done(),
                    "cancelled": t.cancelled() if t.done() else False,
                    "coro_repr": repr(t.get_coro()),
                    "stack": stack_frames,
                }
            )
        return web.json_response({"tasks": out})

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(orchestrator.health())

    from pathlib import Path
    from .notifications.telegram import TelegramConfig, TelegramService, load_env_file

    tg_holder: dict[str, TelegramService | None] = {"service": None}

    async def handle_telegram_status(request: web.Request) -> web.Response:
        svc = tg_holder["service"]
        if svc is None:
            return web.json_response(
                {
                    "enabled": False,
                    "running": False,
                    "connected": False,
                    "last_successful_poll_at": None,
                    "last_notification_at": None,
                    "last_error": None,
                    "backoff_seconds": 0.0,
                }
            )
        return web.json_response(svc.status())

    async def _start_telegram(_app: web.Application) -> None:
        wf_path = getattr(orchestrator, "_workflow_path", None)
        project_dir = Path(wf_path).resolve().parent if wf_path else Path.cwd()
        load_env_file(project_dir / ".env")
        api_url = os.environ.get("SYMPHONY_API_URL", "http://127.0.0.1:19999")
        cfg = TelegramConfig.from_env(
            symphony_api_url=api_url,
            state_path=project_dir / ".symphony" / "telegram_state.json",
        )
        if cfg is None:
            return
        svc = TelegramService(cfg)
        if svc.start():
            tg_holder["service"] = svc

    async def _stop_telegram(_app: web.Application) -> None:
        svc = tg_holder["service"]
        if svc is not None:
            await asyncio.to_thread(svc.stop, 3.0)
            tg_holder["service"] = None

    app.on_startup.append(_start_telegram)
    app.on_cleanup.append(_stop_telegram)
    app.router.add_get("/api/v1/health", handle_health)
    app.router.add_get("/api/v1/telegram", handle_telegram_status)
    app.router.add_get("/api/v1/state", handle_state)
    app.router.add_get("/api/v1/refresh", handle_method_not_allowed)
    app.router.add_post("/api/v1/refresh", handle_refresh)
    app.router.add_get("/api/v1/_debug/tasks", handle_debug_tasks)
    # Web app routes (board/issues/workflow/stats + static SPA).
    # Registered before the `{identifier}` catch-alls below so named routes
    # like /api/v1/board resolve to their handlers, not to issue lookup.
    register_web_routes(app, orchestrator)
    app.router.add_post("/api/v1/{identifier}/pause", handle_pause)
    app.router.add_post("/api/v1/{identifier}/resume", handle_resume)
    app.router.add_post("/api/v1/{identifier}/confirm-done", handle_confirm_done)
    app.router.add_post("/api/v1/{identifier}/restore-workspace", handle_restore_workspace)
    app.router.add_post("/api/v1/{identifier}/recover-blocked", handle_recover_blocked)
    app.router.add_post("/api/v1/{identifier}/skip-document", handle_skip_document)
    # Deprecated alias — lane renamed Learn -> Document; old scripts keep working.
    app.router.add_post("/api/v1/{identifier}/skip-learn", handle_skip_document)
    app.router.add_get("/api/v1/{identifier}", handle_issue)

    return app


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


async def run_server(
    app: web.Application, host: str, port: int
) -> tuple[web.AppRunner, int]:
    # The API guard middleware only enforces the loopback Host allowlist
    # when the server itself is loopback-bound; record the bind address.
    app[BIND_HOST_KEY] = host
    if host.lower() not in _LOOPBACK_BINDS and _configured_api_token() is None:
        log.warning(
            "http_server_unauthenticated_on_network_bind",
            host=host,
            hint=f"set {API_TOKEN_ENV} or bind to 127.0.0.1",
        )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    bound_port = port
    for tcp_site in runner.sites:
        sockets = getattr(tcp_site, "_server", None)
        if sockets is not None and getattr(sockets, "sockets", None):
            bound_port = sockets.sockets[0].getsockname()[1]
            break
    log.info("http_server_started", host=host, port=bound_port)
    return runner, bound_port
