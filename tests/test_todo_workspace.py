"""Tests for the personal To-Do workspace, persistence, and Kanban board sync."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from symphony.orchestrator.run_registry import RunRegistry, registry_path_for_workflow
from symphony.orchestrator.run_registry_todo import map_issue_state_to_execution_status
from symphony.server import build_app
from symphony.trackers.file import FileBoardTracker
from symphony.workflow import WorkflowState


WORKFLOW_TEXT = """---
tracker:
  kind: file
  board_root: ./kanban
  active_states: [Todo, "In Progress", Verify, Document]
  terminal_states: ["Human Review", Done, Blocked, Archive, Cancelled]

agent:
  kind: codex

prompts:
  stages:
    Todo: ./prompts/stages/todo.md
    "In Progress": ./prompts/stages/in-progress.md
---

You are working on {{ issue.identifier }}.
"""


class _StubOrchestrator:
    def __init__(self, workflow_state: WorkflowState) -> None:
        self._workflow_state = workflow_state
        self.running_identifiers: dict[str, str] = {}
        self.refresh_calls = 0

    @property
    def workflow_state(self) -> WorkflowState:
        return self._workflow_state

    def snapshot(self) -> dict[str, Any]:
        return {
            "generated_at": "2026-12-28T00:00:00Z",
            "counts": {
                "running": len(self.running_identifiers),
                "retrying": 0,
            },
            "running": [
                {
                    "issue_identifier": ident,
                    "issue_id": ident,
                    "state": "In Progress",
                    "turn_count": 1,
                    "agent_kind": "codex",
                    "tokens": {"total_tokens": 0},
                }
                for ident in self.running_identifiers
            ],
            "retrying": [],
            "codex_totals": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "seconds_running": 0.0,
            },
            "rate_limits": None,
        }

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "version": "test",
            "workflow_path": str(self._workflow_state.path),
        }

    def request_refresh(self) -> bool:
        self.refresh_calls += 1
        return False

    def issue_attention(self, _issue: Any) -> dict[str, Any] | None:
        return None

    def schedule_snapshot(self) -> dict[str, Any]:
        return {"schema_version": 1, "nodes": {}}

    def find_running_issue_id(self, identifier: str) -> str | None:
        return self.running_identifiers.get(identifier)

    async def confirm_done(self, identifier: str) -> dict[str, Any]:
        cfg = self._workflow_state.current()
        assert cfg is not None
        tracker = FileBoardTracker(cfg.tracker)
        tracker.transition(identifier, "Done")
        return {"identifier": identifier, "state": "Done"}


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[Path, WorkflowState, _StubOrchestrator]:
    wf_path = tmp_path / "WORKFLOW.md"
    wf_path.write_text(WORKFLOW_TEXT, encoding="utf-8")
    (tmp_path / "kanban").mkdir()
    (tmp_path / "prompts" / "stages").mkdir(parents=True)
    (tmp_path / "prompts" / "stages" / "todo.md").write_text("todo", encoding="utf-8")
    (tmp_path / "prompts" / "stages" / "in-progress.md").write_text(
        "in progress", encoding="utf-8"
    )
    wf_state = WorkflowState(wf_path)
    wf_state.reload()
    orch = _StubOrchestrator(wf_state)
    return tmp_path, wf_state, orch


@pytest_asyncio.fixture
async def client(
    workspace: tuple[Path, WorkflowState, _StubOrchestrator],
) -> TestClient:
    _, _, orch = workspace
    app = build_app(orch)  # type: ignore[arg-type]
    server = TestServer(app)
    tc = TestClient(server)
    await tc.start_server()
    try:
        yield tc
    finally:
        await tc.close()


@pytest.mark.asyncio
async def test_project_and_todo_crud_and_reorder(client: TestClient) -> None:
    # Create project
    r = await client.post(
        "/api/v1/todos/projects",
        json={"name": "Build a Fitness Tracking App", "description": "MVP"},
    )
    assert r.status == 201
    proj = await r.json()
    pid = proj["project_id"]
    assert proj["name"] == "Build a Fitness Tracking App"

    # Update project (rename + collapse)
    r = await client.patch(
        f"/api/v1/todos/projects/{pid}",
        json={"name": "Fitness Tracker", "collapsed": True},
    )
    assert r.status == 200
    updated_proj = await r.json()
    assert updated_proj["name"] == "Fitness Tracker"
    assert updated_proj["collapsed"] is True

    # Create project item and standalone item
    r1 = await client.post(
        "/api/v1/todos",
        json={
            "title": "Build frontend",
            "project_id": pid,
            "description": "React UI",
            "execution_instructions": "Use Vite and add unit tests",
            "priority": 0,
            "due_date": "2026-12-28",
        },
    )
    assert r1.status == 201
    t1 = await r1.json()

    r2 = await client.post(
        "/api/v1/todos",
        json={"title": "Research requirements", "project_id": pid, "priority": 2},
    )
    assert r2.status == 201
    t2 = await r2.json()

    r3 = await client.post("/api/v1/todos", json={"title": "Standalone errand"})
    assert r3.status == 201
    t3 = await r3.json()
    assert t3["project_id"] is None

    # Reorder project items: t2 before t1
    rr = await client.post(
        "/api/v1/todos/reorder",
        json={"ordered_ids": [t2["todo_id"], t1["todo_id"]], "project_id": pid},
    )
    assert rr.status == 200

    # List & verify order + summary
    rl = await client.get("/api/v1/todos")
    assert rl.status == 200
    data = await rl.json()
    assert len(data["projects"]) == 1
    assert [i["todo_id"] for i in data["items"] if i["project_id"] == pid] == [
        t2["todo_id"],
        t1["todo_id"],
    ]
    assert data["summary"]["total"] == 3
    assert data["summary"]["completed"] == 0

    # Manual completion
    rp = await client.patch(
        f"/api/v1/todos/{t3['todo_id']}", json={"completed": True}
    )
    assert rp.status == 200
    assert (await rp.json())["completed"] is True

    # Delete project keeps tasks as standalone
    rd = await client.delete(f"/api/v1/todos/projects/{pid}")
    assert rd.status == 200
    rl2 = await client.get("/api/v1/todos")
    data2 = await rl2.json()
    assert data2["projects"] == []
    assert all(i["project_id"] is None for i in data2["items"])


@pytest.mark.asyncio
async def test_subtasks_and_persistence_across_restart(
    workspace: tuple[Path, WorkflowState, _StubOrchestrator],
) -> None:
    tmp_path, wf_state, _ = workspace
    orch1 = _StubOrchestrator(wf_state)
    app1 = build_app(orch1)  # type: ignore[arg-type]
    tc1 = TestClient(TestServer(app1))
    await tc1.start_server()
    try:
        r = await tc1.post("/api/v1/todos", json={"title": "Implement auth"})
        assert r.status == 201
        tid = (await r.json())["todo_id"]

        rs1 = await tc1.post(
            f"/api/v1/todos/{tid}/subtasks", json={"title": "Add JWT middleware"}
        )
        assert rs1.status == 201
        sid = (await rs1.json())["subtask_id"]

        rs2 = await tc1.patch(
            f"/api/v1/todos/{tid}/subtasks/{sid}", json={"completed": True}
        )
        assert rs2.status == 200
        assert (await rs2.json())["completed"] is True
    finally:
        await tc1.close()

    # Simulate full server restart against same WORKFLOW.md / state.db
    orch2 = _StubOrchestrator(WorkflowState(tmp_path / "WORKFLOW.md"))
    orch2.workflow_state.reload()
    app2 = build_app(orch2)  # type: ignore[arg-type]
    tc2 = TestClient(TestServer(app2))
    await tc2.start_server()
    try:
        rl = await tc2.get("/api/v1/todos")
        assert rl.status == 200
        items = (await rl.json())["items"]
        assert len(items) == 1
        assert items[0]["title"] == "Implement auth"
        assert len(items[0]["subtasks"]) == 1
        assert items[0]["subtasks"][0]["completed"] is True
    finally:
        await tc2.close()


@pytest.mark.asyncio
async def test_send_to_board_idempotency_and_duplicate_prevention(
    client: TestClient, workspace: tuple[Path, WorkflowState, _StubOrchestrator]
) -> None:
    _, wf_state, orch = workspace
    r1 = await client.post(
        "/api/v1/todos",
        json={
            "title": "Build frontend",
            "description": "Workout dashboard",
            "execution_instructions": "Include responsive layout",
            "priority": 0,
        },
    )
    todo1 = (await r1.json())["todo_id"]

    r2 = await client.post(
        "/api/v1/todos",
        json={"title": "Develop backend"},
    )
    todo2 = (await r2.json())["todo_id"]

    # Send todo1 to board with idempotency_key
    rs = await client.post(
        f"/api/v1/todos/{todo1}/send-to-board",
        json={
            "state": "In Progress",
            "agent_kind": "codex",
            "idempotency_key": "idem-frontend-1",
        },
    )
    assert rs.status == 201
    sent = await rs.json()
    issue_id = sent["issue"]["identifier"]
    assert sent["todo"]["linked_issue_id"] == issue_id
    assert sent["todo"]["execution_status"] == "Executing"
    assert orch.refresh_calls == 1

    # Verify ticket exists on Kanban board and todo2 was NOT submitted
    tracker = FileBoardTracker(wf_state.current().tracker)
    board_issue = tracker.fetch_issue_full_by_id(issue_id)
    assert board_issue is not None
    assert board_issue.title == "Build frontend"
    assert "Include responsive layout" in board_issue.description

    # Same idempotency_key returns 200 idempotent without creating a duplicate
    rs_idem = await client.post(
        f"/api/v1/todos/{todo1}/send-to-board",
        json={"idempotency_key": "idem-frontend-1"},
    )
    assert rs_idem.status == 200
    assert (await rs_idem.json()).get("idempotent") is True

    # Different/missing idempotency_key on already-linked todo returns 409
    rs_dup = await client.post(
        f"/api/v1/todos/{todo1}/send-to-board",
        json={"idempotency_key": "idem-frontend-2"},
    )
    assert rs_dup.status == 409
    assert (await rs_dup.json())["error"]["code"] == "already_sent_to_board"

    # todo2 remains Not Started
    items = (await (await client.get("/api/v1/todos")).json())["items"]
    t2_row = next(i for i in items if i["todo_id"] == todo2)
    assert t2_row["linked_issue_id"] is None
    assert t2_row["execution_status"] == "Not Started"


@pytest.mark.asyncio
async def test_bidirectional_sync_completion_failure_and_safe_delete(
    client: TestClient, workspace: tuple[Path, WorkflowState, _StubOrchestrator]
) -> None:
    _, wf_state, orch = workspace
    tracker = FileBoardTracker(wf_state.current().tracker)

    # Create two todos and send both to board
    t_done_id = (await (await client.post("/api/v1/todos", json={"title": "Task A"})).json())[
        "todo_id"
    ]
    t_fail_id = (await (await client.post("/api/v1/todos", json={"title": "Task B"})).json())[
        "todo_id"
    ]

    res_a = await (
        await client.post(f"/api/v1/todos/{t_done_id}/send-to-board", json={"state": "Todo"})
    ).json()
    res_b = await (
        await client.post(f"/api/v1/todos/{t_fail_id}/send-to-board", json={"state": "Todo"})
    ).json()
    issue_a = res_a["issue"]["identifier"]
    issue_b = res_b["issue"]["identifier"]

    # Initially Added to Board
    items = (await (await client.get("/api/v1/todos")).json())["items"]
    assert next(i for i in items if i["todo_id"] == t_done_id)["execution_status"] == "Added to Board"

    # Transition Task A through Verify -> Human Review -> Done
    assert (await client.patch(f"/api/v1/issues/{issue_a}", json={"state": "Verify"})).status == 200
    items = (await (await client.get("/api/v1/todos")).json())["items"]
    assert next(i for i in items if i["todo_id"] == t_done_id)["execution_status"] == "Review"

    assert (await client.patch(f"/api/v1/issues/{issue_a}", json={"state": "Human Review"})).status == 200
    items = (await (await client.get("/api/v1/todos")).json())["items"]
    assert next(i for i in items if i["todo_id"] == t_done_id)["execution_status"] == "Awaiting Approval"

    assert (await client.patch(f"/api/v1/issues/{issue_a}", json={"state": "Done"})).status == 200
    items = (await (await client.get("/api/v1/todos")).json())["items"]
    row_a = next(i for i in items if i["todo_id"] == t_done_id)
    assert row_a["execution_status"] == "Completed"
    assert row_a["completed"] is True
    assert row_a["completed_at"] is not None

    # Transition Task B to Blocked (failed/cancelled) -> stays actionable & uncompleted
    assert (await client.patch(f"/api/v1/issues/{issue_b}", json={"state": "Blocked"})).status == 200
    items = (await (await client.get("/api/v1/todos")).json())["items"]
    row_b = next(i for i in items if i["todo_id"] == t_fail_id)
    assert row_b["execution_status"] == "Failed"
    assert row_b["completed"] is False

    # Deleting a linked to-do does NOT delete or cancel the Kanban issue
    del_resp = await client.delete(f"/api/v1/todos/{t_fail_id}")
    assert del_resp.status == 200
    assert tracker.fetch_issue_full_by_id(issue_b) is not None


def test_execution_status_mapping_table() -> None:
    assert map_issue_state_to_execution_status(None) == "Not Started"
    assert map_issue_state_to_execution_status("Todo") == "Added to Board"
    assert map_issue_state_to_execution_status("Plan") == "Planning"
    assert map_issue_state_to_execution_status("In Progress") == "Executing"
    assert map_issue_state_to_execution_status("Todo", is_running=True) == "Executing"
    assert map_issue_state_to_execution_status("Human Review") == "Awaiting Approval"
    assert map_issue_state_to_execution_status("Verify") == "Review"
    assert map_issue_state_to_execution_status("Document") == "Review"
    assert map_issue_state_to_execution_status("Done") == "Completed"
    assert map_issue_state_to_execution_status("Blocked") == "Failed"
    assert map_issue_state_to_execution_status("Cancelled") == "Failed"


def test_migration_is_non_destructive(tmp_path: Path) -> None:
    db_path = registry_path_for_workflow(tmp_path / "WORKFLOW.md")
    reg = RunRegistry(db_path)
    try:
        assert reg.schema_version() == 10
        assert reg.schema_is_current()
    finally:
        reg.close()


def test_console_ui_contains_todo_workspace_contract() -> None:
    js = Path("src/symphony/web/static/app.js").read_text(encoding="utf-8")
    css = Path("src/symphony/web/static/style.css").read_text(encoding="utf-8")
    for page in ("Board", "To-Do", "New Task", "Providers", "History", "Settings"):
        assert f"'{page}'" in js
    for view in ("Today", "Upcoming", "All Tasks", "Completed"):
        assert view in js
    assert "Send to Board" in js
    assert "/api/v1/todos" in js
    assert "new-task-project" in js
    assert "browse-proj-path-btn" in js
    assert "new-task-files" in js
    assert "side-attach-files" in js
    assert "board-project-select" in js
    assert "start-board-project-btn" in js
    assert "captureTaskFormDraft" in js
    assert "/api/v1/projects/browse-folder" in js
    assert ".todo-group" in css
    assert ".todo-item" in css


@pytest.mark.asyncio
async def test_issue_attachments_upload_download_and_delete(
    client: TestClient, workspace: tuple[Path, WorkflowState, _StubOrchestrator]
) -> None:
    import base64

    _, wf_state, _ = workspace
    created = await (
        await client.post(
            "/api/v1/issues",
            json={"title": "Review spec PDF", "description": "Check attached spec"},
        )
    ).json()
    issue_id = created["identifier"]

    pdf_bytes = b"%PDF-1.4\n%test\n"
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    up = await client.post(
        f"/api/v1/issues/{issue_id}/attachments",
        json={
            "files": [
                {
                    "name": "spec.pdf",
                    "content_type": "application/pdf",
                    "data_base64": base64.b64encode(pdf_bytes).decode("ascii"),
                },
                {
                    "name": "mockup.png",
                    "content_type": "image/png",
                    "data_base64": base64.b64encode(png_bytes).decode("ascii"),
                },
            ]
        },
    )
    assert up.status == 201
    up_body = await up.json()
    assert len(up_body["attachments"]) == 2

    # Issue detail includes attachments and ticket description records them
    detail = await (await client.get(f"/api/v1/issues/{issue_id}")).json()
    assert len(detail["attachments"]) == 2
    assert "## Attachments" in detail["description"]
    assert "spec.pdf" in detail["description"]

    # Download returns raw bytes with nosniff + sandbox CSP
    dl = await client.get(f"/api/v1/issues/{issue_id}/attachments/spec.pdf")
    assert dl.status == 200
    assert await dl.read() == pdf_bytes
    assert dl.headers.get("X-Content-Type-Options") == "nosniff"
    assert "default-src 'none'" in dl.headers.get("Content-Security-Policy", "")

    # Delete removes attachment
    del_res = await client.delete(f"/api/v1/issues/{issue_id}/attachments/spec.pdf")
    assert del_res.status == 200
    dl_after = await client.get(f"/api/v1/issues/{issue_id}/attachments/spec.pdf")
    assert dl_after.status == 404


@pytest.mark.asyncio
async def test_create_issue_in_selected_registered_project(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    from symphony.projects import Project, ProjectRegistry

    target_dir = tmp_path / "external_proj"
    target_dir.mkdir()
    (target_dir / "kanban").mkdir()
    (target_dir / "prompts" / "stages").mkdir(parents=True)
    (target_dir / "prompts" / "stages" / "todo.md").write_text("todo", encoding="utf-8")
    (target_dir / "prompts" / "stages" / "in-progress.md").write_text("ip", encoding="utf-8")
    wf = target_dir / "WORKFLOW.md"
    wf.write_text(WORKFLOW_TEXT, encoding="utf-8")

    proj = Project(
        id="ext-1",
        name="External App",
        git_repo=str(target_dir),
        workflow=str(wf),
        host="127.0.0.1",
        port=10055,
    )
    monkeypatch.setattr(ProjectRegistry, "get", lambda self, pid: proj if pid == "ext-1" else (_ for _ in ()).throw(KeyError(pid)))

    res = await client.post(
        "/api/v1/projects/ext-1/issues",
        json={
            "title": "Build external feature",
            "description": "See attached doc",
            "state": "Todo",
            "files": [
                {
                    "name": "notes.txt",
                    "content_type": "text/plain",
                    "data_base64": base64.b64encode(b"hello notes").decode("ascii"),
                }
            ],
        },
    )
    assert res.status == 201
    data = await res.json()
    assert data["project_id"] == "ext-1"
    assert data["project_name"] == "External App"
    assert len(data["attachments"]) == 1
    assert (target_dir / "kanban" / f"{data['identifier']}.md").is_file()
    assert (
        target_dir / ".symphony" / "attachments" / data["identifier"] / "files" / "notes.txt"
    ).read_bytes() == b"hello notes"

    # Multi-project board listing, detail, patch, and attachment download/delete
    board_res = await client.get("/api/v1/projects/ext-1/board")
    assert board_res.status == 200
    board_data = await board_res.json()
    assert any(i["identifier"] == data["identifier"] for i in board_data["issues"])

    det_res = await client.get(f"/api/v1/projects/ext-1/issues/{data['identifier']}")
    assert det_res.status == 200
    det_data = await det_res.json()
    assert det_data["attachments"][0]["url"].startswith("/api/v1/projects/ext-1/issues/")

    patch_res = await client.patch(
        f"/api/v1/projects/ext-1/issues/{data['identifier']}",
        json={"state": "In Progress"},
    )
    assert patch_res.status == 200

    att_dl = await client.get(det_data["attachments"][0]["url"])
    assert att_dl.status == 200
    assert await att_dl.read() == b"hello notes"

    att_del = await client.delete(det_data["attachments"][0]["url"])
    assert att_del.status == 200

    # Delete task from external project board
    task_del = await client.delete(f"/api/v1/projects/ext-1/issues/{data['identifier']}")
    assert task_del.status == 200
    assert not (target_dir / "kanban" / f"{data['identifier']}.md").exists()
