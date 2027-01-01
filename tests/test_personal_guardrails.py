"""Regression tests for Phase 1 personal orchestrator guardrails.

Zero AI/Codex quota consumed: uses mocked/scripted backends and local git/SQLite.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from symphony.backends.codex import CodexAppServerBackend
from symphony.errors import TurnTimeout
from symphony.issue import Issue
from symphony.orchestrator.core_support import (
    _is_quota_worker_error,
    _is_retryable_worker_error,
    _worker_error_pause_reason,
)
from symphony.orchestrator.run_registry import RunRegistry
from symphony.webapi.meta_routes import _register_meta_routes
from symphony.workflow import build_service_config, load_workflow
from symphony.workspace import WorkspaceManager

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_phase1_workflow(root: Path) -> Path:
    (root / "kanban").mkdir(exist_ok=True)
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copy2(
        REPO_ROOT / "scripts" / "symphony-setup-worktree.sh",
        root / "scripts" / "symphony-setup-worktree.sh",
    )
    wf = root / "WORKFLOW.md"
    wf.write_text(
        """---
tracker:
  kind: file
  board_root: ./kanban
  active_states: ["In Progress"]
  terminal_states: ["Human Review", Done, Blocked, Archive]
  archive_state: Archive
  archive_after_days: 0
polling:
  interval_ms: 5000
workspace:
  root: ./workspaces
  reuse_policy: refresh
hooks:
  timeout_ms: 60000
  after_create: |
    SYMPHONY_WORKTREE_VENV=0 bash "$SYMPHONY_WORKFLOW_DIR/scripts/symphony-setup-worktree.sh"
  before_remove: |
    set -euo pipefail
    workspace="$PWD"
    if [ "${OS:-}" = "Windows_NT" ]; then
      workspace="$(cygpath -w "$workspace")"
    fi
    cd "${SYMPHONY_WORKFLOW_DIR:?SYMPHONY_WORKFLOW_DIR not set}"
    exec "${SYMPHONY_PYTHON:?SYMPHONY_PYTHON not set}" -m symphony._worktree_cleanup "$workspace" --restore-board-tracking
agent:
  kind: codex
  max_concurrent_agents: 1
  max_turns: 1
  max_total_turns: 1
  max_state_turns: 1
  max_retries: 1
  max_attempts: 1
  max_reopens: 0
  auto_triage_actionable_todo: false
  auto_recover_blocked: false
  crash_continuation: false
  auto_commit_on_done: true
  auto_merge_on_done: false
  auto_merge_push_target: false
  fallback_kinds: []
  stage_contracts: "off"
  no_stage_change_action: "block"
  budget_exhausted_state: "Blocked"
codex:
  command: codex app-server
  reasoning_effort: low
  approval_policy: never
  thread_sandbox: workspace-write
  turn_sandbox_policy:
    type: workspaceWrite
    networkAccess: false
  turn_timeout_ms: 120000
  read_timeout_ms: 60000
  stall_timeout_ms: 120000
server:
  port: 19999
---
Execute {{ issue.identifier }}.
""",
        encoding="utf-8",
    )
    return wf


def test_phase1_workflow_guardrails(tmp_path: Path) -> None:
    wf = _write_phase1_workflow(tmp_path)
    cfg = build_service_config(load_workflow(wf))

    assert cfg.tracker.kind == "file"
    assert cfg.tracker.active_states == ("In Progress",)
    assert "Human Review" in cfg.tracker.terminal_states
    assert cfg.agent.kind == "codex"
    assert cfg.agent.max_concurrent_agents == 1
    assert cfg.agent.max_turns == 1
    assert cfg.agent.max_total_turns == 1
    assert cfg.agent.max_state_turns == 1
    # Upstream quirk: max_retries=0 disables the cap (unlimited retries).
    assert cfg.agent.max_retries == 1
    assert cfg.agent.max_attempts == 1
    assert cfg.agent.auto_recover_blocked is False
    assert cfg.agent.auto_triage_actionable_todo is False
    assert cfg.agent.crash_continuation is False
    assert cfg.agent.auto_merge_on_done is False
    assert cfg.agent.auto_merge_push_target is False
    assert cfg.agent.fallback_kinds == ()
    assert cfg.agent.stage_contracts == "off"
    assert cfg.codex.turn_timeout_ms == 120_000
    assert cfg.codex.stall_timeout_ms == 120_000
    assert cfg.codex.thread_sandbox == "workspace-write"
    assert cfg.codex.turn_sandbox_policy == {
        "type": "workspaceWrite",
        "networkAccess": False,
    }
    assert cfg.codex.approval_policy == "never"


def test_sqlite_wal_persistence_and_duplicate_lease_prevention(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    issue = Issue(
        id="TASK-DUP",
        identifier="TASK-DUP",
        title="Duplicate guard",
        description="Ensure only one worker claims a task.",
        priority=1,
        state="In Progress",
    )
    reg1 = RunRegistry(db_path)
    run1 = reg1.acquire_run(
        issue,
        workspace_path=tmp_path / "ws" / "TASK-DUP",
        attempt=1,
        attempt_kind="initial",
        agent_kind="codex",
    )
    assert run1 is not None
    assert reg1.has_active_lease("TASK-DUP") is True

    # Reload a second RunRegistry instance to verify persistence across restarts.
    reg2 = RunRegistry(db_path)
    assert reg2.has_active_lease("TASK-DUP") is True
    assert (
        reg2.acquire_run(
            issue,
            workspace_path=tmp_path / "ws" / "TASK-DUP",
            attempt=1,
            attempt_kind="initial",
            agent_kind="codex",
        )
        is None
    )

    assert reg1.complete_run(issue_id="TASK-DUP", run_id=run1, status="succeeded") is True
    assert reg2.has_active_lease("TASK-DUP") is False
    reg1.close()
    reg2.close()


def test_dead_owner_stale_lease_reconciliation(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    issue = Issue(
        id="TASK-STALE",
        identifier="TASK-STALE",
        title="Stale lease test",
        description="Simulate dead owner.",
        priority=1,
        state="In Progress",
    )
    reg = RunRegistry(db_path)
    run_id = reg.acquire_run(
        issue,
        workspace_path=tmp_path / "ws" / "TASK-STALE",
        attempt=1,
        attempt_kind="initial",
        agent_kind="codex",
    )
    assert run_id is not None

    # Mark owner_pid to an unused PID so dead-owner reconciliation triggers.
    import sqlite3

    con = sqlite3.connect(db_path)
    con.execute(
        "UPDATE runs SET owner_pid = 999999, owner_boot_id = 'previous-dead-boot' WHERE run_id = ?",
        (run_id,),
    )
    con.commit()
    con.close()

    reclaimed = reg.reclaim_dead_owner_leases()
    assert any(r.run_id == run_id and r.status == "reclaiming" for r in reclaimed)
    # Fail-closed: still fenced until finalized after confirming process exit.
    assert reg.has_active_lease("TASK-STALE") is True

    assert reg.finalize_reclaimed_lease(run_id) is True
    assert reg.has_active_lease("TASK-STALE") is False
    rec = reg.get_run(run_id)
    assert rec is not None
    assert rec.status == "orphaned"
    assert rec.completed_at is not None
    reg.close()


@pytest.mark.parametrize(
    ("reason", "error"),
    [
        ("turn_failed", "You have hit your usage limit. Try again later."),
        ("turn_failed", "insufficient_quota: billing hard limit reached"),
        ("response_error", "quota exceeded for this account"),
    ],
)
def test_quota_exhaustion_stops_without_retry(reason: str, error: str) -> None:
    assert _is_quota_worker_error(reason, error) is True
    assert _is_retryable_worker_error("codex", reason, error) is False
    assert "paused for operator inspection" in _worker_error_pause_reason(reason, error)


def test_permission_error_surfaces_for_human_review_without_retry() -> None:
    reason = "turn_failed"
    error = "permission denied: operation requires approval outside workspace-write sandbox"
    assert _is_retryable_worker_error("codex", reason, error) is False
    pause = _worker_error_pause_reason(reason, error)
    assert "paused for operator inspection" in pause
    assert "permission denied" in pause.lower()


@pytest.mark.asyncio
async def test_codex_turn_timeout_enforces_shared_wall_clock_deadline() -> None:
    codex_cfg = SimpleNamespace(turn_timeout_ms=200)
    backend = object.__new__(CodexAppServerBackend)
    backend._codex = codex_cfg  # type: ignore[attr-defined]
    backend._current_turn_id = None  # type: ignore[attr-defined]
    emitted: list[tuple[str, dict]] = []

    async def fake_emit(kind: str, payload: dict) -> None:
        emitted.append((kind, payload))

    async def fake_request(method: str, params: dict, timeout_s: float) -> dict:
        # Consume ~120 ms of the 200 ms shared wall-clock budget.
        await asyncio.sleep(0.12)
        return {"turn": {"id": "t1", "status": "inProgress"}}

    backend._emit = fake_emit  # type: ignore[attr-defined]
    backend._request = fake_request  # type: ignore[attr-defined]

    completion: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
    start = asyncio.get_running_loop().time()
    with pytest.raises(TurnTimeout):
        await backend._send_turn_and_resolve({}, completion)
    elapsed = asyncio.get_running_loop().time() - start

    # Must expire near 0.2s total, NOT ~0.32s (0.12 + 0.20).
    assert elapsed < 0.30, f"expected shared wall-clock deadline (~0.2s), took {elapsed:.3f}s"
    assert any(payload.get("reason") == "turn_timeout" for _, payload in emitted)


@pytest.mark.asyncio
async def test_providers_endpoint_honest_unavailable_values(tmp_path: Path) -> None:
    reg = RunRegistry(tmp_path / "state.db")
    issue = Issue(
        id="TASK-TOK",
        identifier="TASK-TOK",
        title="Token aggregation test",
        description="Count measured runs.",
        priority=1,
        state="In Progress",
    )
    run_id = reg.acquire_run(
        issue,
        workspace_path=tmp_path / "ws" / "TASK-TOK",
        attempt=1,
        attempt_kind="initial",
        agent_kind="codex",
    )
    assert run_id is not None
    reg.complete_run(
        issue_id="TASK-TOK",
        run_id=run_id,
        status="succeeded",
        now=datetime.now(timezone.utc),
        input_tokens=100,
        output_tokens=50,
        cache_input_tokens=20,
        total_tokens=150,
    )

    cfg = SimpleNamespace(
        agent=SimpleNamespace(kind="codex"),
        codex=SimpleNamespace(model="", reasoning_effort="low"),
        tracker=SimpleNamespace(
            terminal_states=("Human Review", "Done", "Blocked", "Archive"),
            archive_state="Archive",
            active_states=("In Progress",),
        ),
    )
    async def fake_recent_runs(limit: int = 1000):
        rows = reg.recent_runs(limit=limit)
        return [
            {
                "run_id": r.run_id,
                "agent_kind": r.agent_kind,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cache_input_tokens": r.cache_input_tokens,
                "total_tokens": r.total_tokens,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            }
            for r in rows
        ], None

    ctx = SimpleNamespace(config=lambda: cfg, stats=lambda: MagicMock())
    orch = SimpleNamespace(
        recent_runs=fake_recent_runs,
        snapshot=lambda: {
            "generated_at": "2026-12-25T14:00:00Z",
            "counts": {"running": 0, "retrying": 0},
            "running": [],
            "retrying": [],
            "codex_totals": {
                "input_tokens": 100,
                "cache_input_tokens": 20,
                "output_tokens": 50,
                "total_tokens": 150,
                "seconds_running": 10.0,
            },
            "rate_limits": None,
        }
    )
    app = web.Application()
    _register_meta_routes(app, ctx, orch)  # type: ignore[arg-type]

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/v1/providers")
        assert resp.status == 200
        body = await resp.json()

    providers = {p["id"]: p for p in body["providers"]}
    assert "codex" in providers and "agy" in providers
    assert providers["codex"]["rate_limits"] is None
    assert providers["codex"]["rate_limits_status"] == "Unavailable"
    assert providers["codex"]["tokens"]["total"] == 150
    assert providers["codex"]["tokens"]["today"] == 150
    assert providers["codex"]["tokens"]["this_week"] == 150
    assert "agy" in providers
    assert "recommended_auto_provider" in body
    reg.close()


@pytest.mark.asyncio
async def test_workspace_isolation_windows_junction(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows junction test")
    wf = _write_phase1_workflow(tmp_path)
    (tmp_path / "kanban" / ".gitkeep").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    cfg = build_service_config(load_workflow(wf))
    mgr = WorkspaceManager(
        cfg.workspace_root,
        cfg.hooks,
        workflow_dir=tmp_path,
        board_root=cfg.tracker.board_root,
    )
    ws = await mgr.create_or_reuse("ISO-1")
    try:
        assert ws.path.exists()
        assert (ws.path / "kanban").resolve() == cfg.tracker.board_root.resolve()
    finally:
        await mgr.remove(ws.path)
    assert not ws.path.exists()


@pytest.mark.parametrize(
    ("profile", "turns", "timeout_ms", "effort"),
    [
        ("simple", 3, 180_000, "low"),
        ("standard", 5, 600_000, "medium"),
        ("complex", 15, 1_800_000, "high"),
    ],
)
def test_execution_profiles_override_all_turn_and_timeout_budgets(
    tmp_path: Path, profile: str, turns: int, timeout_ms: int, effort: str
) -> None:
    from dataclasses import replace as dc_replace
    from symphony.orchestrator.helpers import _config_for_issue_agent

    wf = _write_phase1_workflow(tmp_path)
    base_cfg = build_service_config(load_workflow(wf))
    # Add a deliberately lower per-state cap to verify the profile overrides it.
    base_cfg = dc_replace(
        base_cfg,
        agent=dc_replace(base_cfg.agent, max_state_turns_by_state={"in progress": 1}),
    )
    issue = Issue(
        id=f"TASK-{profile.upper()}",
        identifier=f"TASK-{profile.upper()}",
        title="Profile budget test",
        description="Ensure profile overrides all lower turn/timeout caps.",
        priority=1,
        state="In Progress",
        labels=(f"profile:{profile}",),
    )
    resolved = _config_for_issue_agent(base_cfg, issue)
    assert resolved.agent.max_turns == turns
    assert resolved.agent.max_total_turns == turns
    assert resolved.agent.max_state_turns == turns
    assert resolved.agent.max_state_turns_by_state == {}
    assert resolved.codex.turn_timeout_ms == timeout_ms
    assert resolved.codex.stall_timeout_ms == timeout_ms
    assert resolved.codex.reasoning_effort == effort
    assert resolved.agy.turn_timeout_ms == timeout_ms
    assert resolved.agy.stall_timeout_ms == timeout_ms


def test_agy_builtin_profile_uses_sandbox_not_dangerously_skip() -> None:
    from symphony.workflow.config import BUILTIN_AGENT_PROFILES

    flags = BUILTIN_AGENT_PROFILES["agy"].unattended_flags
    assert "--dangerously-skip-permissions" not in flags
    assert "--sandbox" in flags
    assert "--mode" in flags and "accept-edits" in flags


def test_choose_auto_provider_deterministic_rules() -> None:
    from symphony.orchestrator.helpers import choose_auto_provider

    codex_ok = {
        "id": "codex",
        "configured": True,
        "auth_status": "Logged in using ChatGPT",
        "active_sessions": 0,
        "rate_limits": {"primary": {"usedPercent": 60}},  # 40% remaining
    }
    agy_ok = {
        "id": "agy",
        "configured": True,
        "auth_status": "Authenticated (agy CLI)",
        "active_sessions": 0,
        "rate_limits": {"windows": [{"label": "Five Hour Limit Remaining", "remaining_percent": 83}]},
    }
    # Higher known remaining 5h quota wins when both idle.
    assert choose_auto_provider([codex_ok, agy_ok]) == "agy"
    # User preference wins when eligible.
    assert choose_auto_provider([codex_ok, agy_ok], preference="codex") == "codex"
    # Fewer active sessions wins over higher quota.
    assert choose_auto_provider([codex_ok, {**agy_ok, "active_sessions": 1}]) == "codex"
    # 0% quota provider is excluded cleanly.
    agy_empty = {
        **agy_ok,
        "rate_limits": {"windows": [{"label": "Five Hour Limit Remaining", "remaining_percent": 0}]},
    }
    assert choose_auto_provider([codex_ok, agy_empty], preference="agy") == "codex"
    # Returns None when no provider is authenticated/available.
    assert choose_auto_provider([{**codex_ok, "auth_status": "Not logged in"}, agy_empty]) is None


def test_worktree_cleanup_skips_unreadable_pytest_cache(tmp_path: Path, monkeypatch) -> None:
    """Regression for TASK-4: Windows sandbox ACLs on .pytest_cache must not crash cleanup."""
    from symphony import _worktree_cleanup as wc

    host = tmp_path / "repo"
    ws = tmp_path / "ws" / "TASK-4"
    host.mkdir()
    ws.mkdir(parents=True)
    cache_dir = ws / ".pytest_cache"
    cache_dir.mkdir()

    monkeypatch.setattr(wc, "_board_links", lambda h, w: ([], []))
    removed: list[Path] = []
    monkeypatch.setattr(wc, "_remove", lambda h, w: removed.append(w))

    def fake_walk(path, topdown=True, followlinks=False, onerror=None):
        if onerror is not None:
            onerror(PermissionError(13, "Access is denied", str(cache_dir)))
        return iter([])

    monkeypatch.setattr(wc.os, "walk", fake_walk)
    # Must NOT raise on .pytest_cache.
    wc._cleanup_registered(host, ws, restore_board_tracking=False)
    assert removed == [ws]

    # Must STILL raise on unexpected non-cache directories.
    secret_dir = ws / "important_dir"
    secret_dir.mkdir()

    def fake_walk_secret(path, topdown=True, followlinks=False, onerror=None):
        if onerror is not None:
            onerror(PermissionError(13, "Access is denied", str(secret_dir)))
        return iter([])

    monkeypatch.setattr(wc.os, "walk", fake_walk_secret)
    with pytest.raises(PermissionError):
        wc._cleanup_registered(host, ws, restore_board_tracking=False)


def test_failure_classification_and_shared_budget_recovery() -> None:
    from symphony.orchestrator.recovery import (
        SharedTaskBudget,
        classify_failure,
        decide_recovery,
    )

    assert classify_failure("hook", "PermissionError: [WinError 5] Access is denied: '.pytest_cache'") == "workspace_git"
    assert classify_failure("err", "npm ERR! code ENOENT") == "dependency_install"
    assert classify_failure("err", "SyntaxError: unexpected token") == "compilation"
    assert classify_failure("err", "AssertionError: 1 != 2 in pytest") == "test_failure"
    assert classify_failure("err", "connection reset by peer") == "network_transient"
    assert classify_failure("err", "turn_timeout") == "process_crash"
    assert classify_failure("err", "You have hit your usage limit. Try again later.") == "quota_exhausted"
    assert classify_failure("err", "permission denied: requires approval") == "permission_auth"
    assert classify_failure("err", "ambiguous requirement: needs clarification") == "ambiguous_requirements"
    assert classify_failure("err", "unexpected boom") == "runtime_error"

    # Standard profile: 5 turns, 600s, max 1 additional specialist/recovery worker.
    b = SharedTaskBudget.for_profile("TASK-4", "standard")
    d1 = decide_recovery("hook", "PermissionError: .pytest_cache", b)
    assert d1.action == "deterministic_recover"
    # Second identical error triggers 1 bounded specialist delegation.
    d2 = decide_recovery("hook", "PermissionError: .pytest_cache", b)
    assert d2.action == "delegate_specialist"
    assert b.register_delegate("recovery-1", depth=0) is True
    # No recursive delegation allowed (depth > 0).
    assert b.can_delegate(depth=1) is False
    # No second delegate allowed under Standard profile.
    assert b.register_delegate("recovery-2", depth=0) is False
    # Third identical error escalates to human cleanly.
    d3 = decide_recovery("hook", "PermissionError: .pytest_cache", b)
    assert d3.action == "escalate_human"
    # Quota exhaustion always escalates immediately.
    d_q = decide_recovery("turn_failed", "You have hit your usage limit. Try again later.", b)
    assert d_q.action == "escalate_human"
    # Shared budget exhaustion always escalates.
    b.record_consumption(turns=5)
    d_b = decide_recovery("err", "AssertionError: new test", b)
    assert d_b.action == "escalate_human"


@pytest.mark.parametrize("state_name", ["Human Review", "Blocked", "Failed"])
def test_reconcile_source_preserves_review_blocked_failed_workspaces(state_name: str) -> None:
    """Guard against regressing terminal reconciliation back to deleting review worktrees."""
    text = (REPO_ROOT / "src" / "symphony" / "orchestrator" / "retry_reconcile.py").read_text(
        encoding="utf-8"
    )
    assert "reconcile_terminal_cleanup_preserved_workspace" in text
    assert f'"{state_name.lower()}"' in text


@pytest.mark.asyncio
async def test_restore_workspace_endpoint_recovers_from_git_branch(tmp_path: Path) -> None:
    from symphony.server import build_app

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "kanban").mkdir()
    (repo / "kanban" / ".gitkeep").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Create a commit on symphony/TASK-REC simulating preserved work.
    subprocess.run(["git", "checkout", "-b", "symphony/TASK-REC"], cwd=repo, check=True, capture_output=True)
    (repo / "index.html").write_text("<h1>Recovered</h1>", encoding="utf-8")
    subprocess.run(["git", "add", "index.html"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "TASK-REC deliverable"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)

    ws_root = tmp_path / "ws"
    ws_path = ws_root / "TASK-REC"
    cfg = SimpleNamespace(
        tracker=SimpleNamespace(board_root=repo / "kanban"),
        agent=SimpleNamespace(kind="codex"),
    )
    ws_mgr = SimpleNamespace(path_for=lambda ident: ws_root / ident)
    orch = SimpleNamespace(
        _workflow_state=SimpleNamespace(current=lambda: cfg),
        _workspace_manager=ws_mgr,
        _workflow_path=repo / "WORKFLOW.md",
        snapshot=lambda: {"counts": {"running": 0, "retrying": 0}, "running": [], "retrying": []},
        health=lambda: {"status": "ok"},
    )
    # Build minimal aiohttp app mounting restore-workspace via server.build_app check.
    app = build_app(orch)  # type: ignore[arg-type]
    async with TestClient(TestServer(app)) as client:
        missing = await client.post("/api/v1/TASK-NOPE/restore-workspace")
        assert missing.status == 404
        ok = await client.post("/api/v1/TASK-REC/restore-workspace")
        assert ok.status == 200
        body = await ok.json()
        assert body["restored"] is True
        assert (ws_path / "index.html").read_text(encoding="utf-8") == "<h1>Recovered</h1>"
        # Clean up worktree registration cleanly.
        subprocess.run(["git", "worktree", "remove", "--force", str(ws_path)], cwd=repo, check=False, capture_output=True)
