"""Routes: stats, SPA index and static assets."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from aiohttp import web

from ..orchestrator import Orchestrator
from .context import _Ctx
from .security import (
    STATIC_DIR,
    _json_error,
    _wrap,
)


_ASSET_URL = re.compile(r'(?<=")/static/([\w.-]+)(?=")')
_AUTH_CACHE: dict[str, tuple[float, str]] = {}
_AUTH_CACHE_TTL_S = 60.0


def _codex_auth_status() -> str:
    """Return official `codex login status` output without calling any API."""
    now = time.monotonic()
    cached = _AUTH_CACHE.get("codex")
    if cached is not None and (now - cached[0]) < _AUTH_CACHE_TTL_S:
        return cached[1]
    binary = shutil.which("codex")
    if not binary:
        status = "Unavailable (codex CLI not found)"
    else:
        try:
            res = subprocess.run(
                [binary, "login", "status"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            text = (res.stdout or res.stderr or "").strip().splitlines()
            status = text[0].strip() if text else ("Authenticated" if res.returncode == 0 else "Unavailable")
        except (OSError, subprocess.SubprocessError):
            status = "Unavailable"
    _AUTH_CACHE["codex"] = (now, status)
    return status


def _agy_status_and_quota() -> tuple[str, dict[str, Any] | None]:
    """Return official `agy usage` status and parsed quota windows (60s cache)."""
    now = time.monotonic()
    cached = _AUTH_CACHE.get("agy_status_quota")
    if cached is not None and (now - cached[0]) < _AUTH_CACHE_TTL_S:
        parts = cached[1].split("\0", 1)
        if len(parts) == 2:
            import json
            return parts[0], (json.loads(parts[1]) if parts[1] else None)
    binary = shutil.which("agy")
    if not binary:
        return "Unavailable (agy CLI not found)", None
    try:
        res = subprocess.run(
            [binary, "usage"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            err_line = (res.stderr or res.stdout or "").strip().splitlines()
            msg = err_line[0].strip() if err_line else "Unavailable (not authenticated)"
            return msg, None
        windows: list[dict[str, Any]] = []
        for line in (res.stdout or "").splitlines():
            cols = [c.strip() for c in line.split("\t") if c.strip()]
            if len(cols) >= 3 and cols[2].endswith("%"):
                try:
                    pct = float(cols[2].rstrip("%"))
                except ValueError:
                    continue
                windows.append(
                    {
                        "group": cols[0],
                        "label": cols[1],
                        "remaining_percent": pct,
                        "reset_at": cols[3] if len(cols) >= 4 else None,
                    }
                )
        auth = "Authenticated (agy CLI)"
        rl = {"windows": windows} if windows else None
        import json
        _AUTH_CACHE["agy_status_quota"] = (now, f"{auth}\0{json.dumps(rl) if rl else ''}")
        return auth, rl
    except (OSError, subprocess.SubprocessError):
        return "Unavailable", None


def _parse_run_timestamp(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _run_field(run: Any, name: str) -> Any:
    if isinstance(run, dict):
        return run.get(name)
    return getattr(run, name, None)


def _aggregate_provider_tokens(runs: list[Any], agent_kind: str) -> dict[str, Any]:
    """Sum measurable token usage from state.db runs for one provider."""
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=day_start.weekday())
    today = 0
    week = 0
    total = 0
    input_t = 0
    output_t = 0
    cache_t = 0
    measured_runs = 0
    for run in runs:
        if (str(_run_field(run, "agent_kind") or "")).lower() != agent_kind.lower():
            continue
        r_total = _run_field(run, "total_tokens")
        r_in = _run_field(run, "input_tokens")
        r_out = _run_field(run, "output_tokens")
        r_cache = _run_field(run, "cache_input_tokens")
        if r_total is None and r_in is None and r_out is None:
            continue
        # Plain-text CLIs (e.g., agy --print) report 0 when token telemetry is
        # unavailable; treat all-zero totals as unavailable rather than 0.
        if (r_total or 0) == 0 and (r_in or 0) == 0 and (r_out or 0) == 0:
            continue
        measured_runs += 1
        t = int(r_total if r_total is not None else ((r_in or 0) + (r_out or 0)))
        total += t
        input_t += int(r_in or 0)
        output_t += int(r_out or 0)
        cache_t += int(r_cache or 0)
        stamp = (
            _parse_run_timestamp(_run_field(run, "completed_at"))
            or _parse_run_timestamp(_run_field(run, "updated_at"))
            or _parse_run_timestamp(_run_field(run, "started_at"))
        )
        if stamp is not None:
            if stamp >= day_start:
                today += t
            if stamp >= week_start:
                week += t
    if measured_runs == 0:
        return {
            "measured_runs": 0,
            "today": None,
            "this_week": None,
            "total": None,
            "input_tokens": None,
            "output_tokens": None,
            "cache_input_tokens": None,
        }
    return {
        "measured_runs": measured_runs,
        "today": today,
        "this_week": week,
        "total": total,
        "input_tokens": input_t,
        "output_tokens": output_t,
        "cache_input_tokens": cache_t,
    }


def _versioned_index() -> str:
    """The page, with each script and style address carrying a content hash.

    A browser that cached a file from a build without `no-cache` keeps using it
    under the old address, so a changed file needs a new one.
    """

    def add_version(match: re.Match[str]) -> str:
        digest = hashlib.sha256((STATIC_DIR / match[1]).read_bytes()).hexdigest()
        return f"{match[0]}?v={digest[:12]}"

    return _ASSET_URL.sub(add_version, (STATIC_DIR / "index.html").read_text(encoding="utf-8"))


async def _revalidate_ui_files(
    request: web.Request, response: web.StreamResponse
) -> None:
    """Make browsers check the page and its scripts against the ETag.

    They only work as a set, and without this a browser may keep an old script
    next to a new one after an upgrade.
    """
    if request.path == "/" or request.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-cache")


def _register_meta_routes(
    app: web.Application, ctx: _Ctx, orchestrator: Orchestrator
) -> None:
    async def handle_stats(request: web.Request) -> web.Response:
        try:
            days = int(request.query.get("days", "30"))
        except ValueError:
            return _json_error(400, "invalid_days", "days must be an integer")
        days = max(1, min(days, 365))
        cfg = ctx.config()
        # Completion = arrival in "Done" when the board has one; otherwise
        # any terminal state that is not a parking lane.
        terminal = {s.lower() for s in cfg.tracker.terminal_states}
        skip = {cfg.tracker.archive_state.lower(), "cancelled", "blocked"}
        done_states = {"done"} if "done" in terminal else (terminal - skip or {"done"})
        aggregated = await asyncio.to_thread(
            ctx.stats().aggregate, days, done_states, cfg.tracker.active_states
        )
        snapshot = orchestrator.snapshot()
        aggregated["live"] = {
            "running": snapshot["counts"]["running"],
            "retrying": snapshot["counts"]["retrying"],
            "session_totals": snapshot["codex_totals"],
        }
        return web.json_response(aggregated)

    async def handle_index(request: web.Request) -> web.StreamResponse:
        try:
            page = await asyncio.to_thread(_versioned_index)
        except FileNotFoundError:
            return web.Response(
                text="symphony web UI assets missing; reinstall the package",
                status=503,
            )
        etag = hashlib.sha256(page.encode("utf-8")).hexdigest()
        known = request.if_none_match or ()
        if any(tag.value in (etag, "*") for tag in known):
            response = web.Response(status=304)
        else:
            response = web.Response(text=page, content_type="text/html")
        response.etag = etag
        return response

    async def handle_providers(request: web.Request) -> web.Response:
        cfg = ctx.config()
        snapshot = orchestrator.snapshot()
        running = snapshot.get("running") or []
        codex_active = sum(
            1 for row in running if (row.get("agent_kind") or cfg.agent.kind or "").lower() == "codex"
        )
        auth_status = await asyncio.to_thread(_codex_auth_status)
        runs, registry_error = await orchestrator.recent_runs(limit=1000)
        codex_tokens = _aggregate_provider_tokens(runs, "codex") if not registry_error else {
            "measured_runs": 0,
            "today": None,
            "this_week": None,
            "total": None,
            "input_tokens": None,
            "output_tokens": None,
            "cache_input_tokens": None,
        }
        rl = snapshot.get("rate_limits")
        codex_card = {
            "id": "codex",
            "name": "Codex CLI",
            "configured": cfg.agent.kind == "codex" or bool(shutil.which("codex")),
            "auth_status": auth_status,
            "model": cfg.codex.model or "CLI default",
            "reasoning_effort": cfg.codex.reasoning_effort or None,
            "active_sessions": codex_active,
            "rate_limits": rl if rl is not None else None,
            "rate_limits_status": "available" if rl is not None else "Unavailable",
            "tokens": codex_tokens,
        }
        agy_active = sum(
            1 for row in running if (row.get("agent_kind") or "").lower() == "agy"
        )
        agy_auth, agy_rl = await asyncio.to_thread(_agy_status_and_quota)
        agy_tokens = _aggregate_provider_tokens(runs, "agy") if not registry_error else {
            "measured_runs": 0,
            "today": None,
            "this_week": None,
            "total": None,
            "input_tokens": None,
            "output_tokens": None,
            "cache_input_tokens": None,
        }
        agy_card = {
            "id": "agy",
            "name": "Antigravity CLI",
            "configured": bool(shutil.which("agy")),
            "auth_status": agy_auth,
            "model": "CLI default",
            "active_sessions": agy_active,
            "rate_limits": agy_rl,
            "rate_limits_status": "available" if agy_rl is not None else "Unavailable",
            "tokens": agy_tokens,
        }
        from ..orchestrator.helpers import choose_auto_provider
        providers_list = [codex_card, agy_card]
        recommended = choose_auto_provider(providers_list)
        return web.json_response(
            {
                "generated_at": snapshot.get("generated_at"),
                "providers": providers_list,
                "recommended_auto_provider": recommended,
                "note": "Quota fields show Unavailable unless officially reported by the provider protocol. No mid-task failover is performed.",
            }
        )

    app.on_response_prepare.append(_revalidate_ui_files)
    app.router.add_get("/api/v1/stats", _wrap(handle_stats))
    app.router.add_get("/api/v1/providers", _wrap(handle_providers))
    app.router.add_get("/", handle_index)
    if STATIC_DIR.is_dir():
        app.router.add_static("/static/", STATIC_DIR, show_index=False)
