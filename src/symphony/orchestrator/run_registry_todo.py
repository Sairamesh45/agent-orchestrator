"""Personal To-Do workspace persistence and board sync for the run registry."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from typing import Any, Mapping, Sequence

from .run_registry_base import _RunRegistryBase
from .run_registry_records import _iso, _utc

EXECUTION_STATUSES = (
    "Not Started",
    "Added to Board",
    "Planning",
    "Executing",
    "Awaiting Approval",
    "Review",
    "Completed",
    "Failed",
)


def map_issue_state_to_execution_status(
    issue_state: str | None, *, is_running: bool = False
) -> str:
    """Map a Kanban ticket state + live run state to a To-Do execution status."""
    if not issue_state or not str(issue_state).strip():
        return "Not Started"
    s = str(issue_state).strip().lower()
    if s in ("done", "archive"):
        return "Completed"
    if s in ("failed", "cancelled", "blocked"):
        return "Failed"
    if s == "human review":
        return "Awaiting Approval"
    if s in ("verify", "qa", "review", "document", "learn"):
        return "Review"
    if is_running or s in ("in progress", "build", "doing"):
        return "Executing"
    if s in ("intake", "research", "plan"):
        return "Planning"
    if s in ("todo", "ready"):
        return "Added to Board"
    return "Added to Board"


def _row_to_project(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "project_id": str(row["project_id"]),
        "name": str(row["name"]),
        "description": str(row["description"] or ""),
        "color": str(row["color"] or ""),
        "sort_order": int(row["sort_order"] or 0),
        "collapsed": bool(row["collapsed"]),
        "archived": bool(row["archived"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _row_to_subtask(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "subtask_id": str(row["subtask_id"]),
        "todo_id": str(row["todo_id"]),
        "title": str(row["title"]),
        "completed": bool(row["completed"]),
        "sort_order": int(row["sort_order"] or 0),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _row_to_todo(
    row: sqlite3.Row, subtasks: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "todo_id": str(row["todo_id"]),
        "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
        "title": str(row["title"]),
        "description": str(row["description"] or ""),
        "execution_instructions": str(row["execution_instructions"] or ""),
        "priority": int(row["priority"] if row["priority"] is not None else 1),
        "due_date": str(row["due_date"]) if row["due_date"] is not None else None,
        "completed": bool(row["completed"]),
        "completed_at": (
            str(row["completed_at"]) if row["completed_at"] is not None else None
        ),
        "sort_order": int(row["sort_order"] or 0),
        "linked_issue_id": (
            str(row["linked_issue_id"]) if row["linked_issue_id"] is not None else None
        ),
        "linked_issue_state": (
            str(row["linked_issue_state"])
            if row["linked_issue_state"] is not None
            else None
        ),
        "execution_status": str(row["execution_status"] or "Not Started"),
        "submission_idempotency_key": (
            str(row["submission_idempotency_key"])
            if row["submission_idempotency_key"] is not None
            else None
        ),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "subtasks": subtasks if subtasks is not None else [],
    }


class _TodoRegistry(_RunRegistryBase):
    """CRUD, ordering, subtasks, and Kanban sync for personal To-Do items."""

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    def list_todo_projects(
        self, *, include_archived: bool = False
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        where = "" if include_archived else "WHERE archived = 0"
        rows = conn.execute(
            f"""
            SELECT * FROM todo_projects
            {where}
            ORDER BY sort_order ASC, created_at ASC
            """
        ).fetchall()
        return [_row_to_project(r) for r in rows]

    def get_todo_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._connect().execute(
            "SELECT * FROM todo_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        return _row_to_project(row) if row is not None else None

    def create_todo_project(
        self,
        *,
        name: str,
        description: str = "",
        color: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("project name cannot be empty")
        conn = self._connect()
        stamp = _iso(_utc(now))
        project_id = f"proj_{uuid.uuid4().hex[:12]}"
        conn.execute("BEGIN IMMEDIATE")
        try:
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM todo_projects"
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO todo_projects (
                    project_id, name, description, color, sort_order,
                    collapsed, archived, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    project_id,
                    clean_name,
                    description.strip(),
                    color.strip(),
                    int(max_order) + 1,
                    stamp,
                    stamp,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        proj = self.get_todo_project(project_id)
        assert proj is not None
        return proj

    def update_todo_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        color: str | None = None,
        collapsed: bool | None = None,
        archived: bool | None = None,
        sort_order: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        stamp = _iso(_utc(now))
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM todo_projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if existing is None:
                conn.execute("COMMIT")
                return None
            new_name = existing["name"] if name is None else name.strip()
            if not new_name:
                raise ValueError("project name cannot be empty")
            conn.execute(
                """
                UPDATE todo_projects
                SET name = ?,
                    description = ?,
                    color = ?,
                    collapsed = ?,
                    archived = ?,
                    sort_order = ?,
                    updated_at = ?
                WHERE project_id = ?
                """,
                (
                    new_name,
                    existing["description"] if description is None else description.strip(),
                    existing["color"] if color is None else color.strip(),
                    int(existing["collapsed"] if collapsed is None else bool(collapsed)),
                    int(existing["archived"] if archived is None else bool(archived)),
                    int(existing["sort_order"] if sort_order is None else sort_order),
                    stamp,
                    project_id,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return self.get_todo_project(project_id)

    def delete_todo_project(
        self, project_id: str, *, delete_items: bool = False
    ) -> bool:
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if delete_items:
                conn.execute(
                    "DELETE FROM todo_items WHERE project_id = ?",
                    (project_id,),
                )
            else:
                conn.execute(
                    "UPDATE todo_items SET project_id = NULL WHERE project_id = ?",
                    (project_id,),
                )
            cur = conn.execute(
                "DELETE FROM todo_projects WHERE project_id = ?",
                (project_id,),
            )
            deleted = cur.rowcount > 0
            conn.execute("COMMIT")
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # To-Do Items
    # ------------------------------------------------------------------

    def _subtasks_by_todo_ids(
        self, conn: sqlite3.Connection, todo_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        if not todo_ids:
            return {}
        placeholders = ",".join("?" for _ in todo_ids)
        rows = conn.execute(
            f"""
            SELECT * FROM todo_subtasks
            WHERE todo_id IN ({placeholders})
            ORDER BY sort_order ASC, created_at ASC
            """,
            tuple(todo_ids),
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {tid: [] for tid in todo_ids}
        for r in rows:
            grouped.setdefault(str(r["todo_id"]), []).append(_row_to_subtask(r))
        return grouped

    def list_todo_items(self) -> list[dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT * FROM todo_items
            ORDER BY sort_order ASC, created_at ASC
            """
        ).fetchall()
        ids = [str(r["todo_id"]) for r in rows]
        subtasks = self._subtasks_by_todo_ids(conn, ids)
        return [_row_to_todo(r, subtasks.get(str(r["todo_id"]), [])) for r in rows]

    def get_todo_item(self, todo_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM todo_items WHERE todo_id = ?",
            (todo_id,),
        ).fetchone()
        if row is None:
            return None
        subtasks = self._subtasks_by_todo_ids(conn, [todo_id]).get(todo_id, [])
        return _row_to_todo(row, subtasks)

    def get_todo_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM todo_items WHERE submission_idempotency_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        tid = str(row["todo_id"])
        subtasks = self._subtasks_by_todo_ids(conn, [tid]).get(tid, [])
        return _row_to_todo(row, subtasks)

    def create_todo_item(
        self,
        *,
        title: str,
        project_id: str | None = None,
        description: str = "",
        execution_instructions: str = "",
        priority: int = 1,
        due_date: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("to-do title cannot be empty")
        if priority not in (0, 1, 2):
            raise ValueError("priority must be 0 (High), 1 (Medium), or 2 (Low)")
        clean_proj = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
        clean_due = due_date.strip() if isinstance(due_date, str) and due_date.strip() else None

        conn = self._connect()
        stamp = _iso(_utc(now))
        todo_id = f"todo_{uuid.uuid4().hex[:12]}"
        conn.execute("BEGIN IMMEDIATE")
        try:
            if clean_proj is not None:
                proj = conn.execute(
                    "SELECT 1 FROM todo_projects WHERE project_id = ?",
                    (clean_proj,),
                ).fetchone()
                if proj is None:
                    raise ValueError(f"unknown project {clean_proj}")
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM todo_items"
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO todo_items (
                    todo_id, project_id, title, description, execution_instructions,
                    priority, due_date, completed, completed_at, sort_order,
                    linked_issue_id, linked_issue_state, execution_status,
                    submission_idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, NULL, NULL, 'Not Started', NULL, ?, ?)
                """,
                (
                    todo_id,
                    clean_proj,
                    clean_title,
                    description,
                    execution_instructions,
                    priority,
                    clean_due,
                    int(max_order) + 1,
                    stamp,
                    stamp,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        item = self.get_todo_item(todo_id)
        assert item is not None
        return item

    def update_todo_item(
        self,
        todo_id: str,
        *,
        title: str | None = None,
        project_id: str | None = None,
        clear_project: bool = False,
        description: str | None = None,
        execution_instructions: str | None = None,
        priority: int | None = None,
        due_date: str | None = None,
        clear_due_date: bool = False,
        completed: bool | None = None,
        sort_order: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        stamp = _iso(_utc(now))
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM todo_items WHERE todo_id = ?",
                (todo_id,),
            ).fetchone()
            if existing is None:
                conn.execute("COMMIT")
                return None
            new_title = existing["title"] if title is None else title.strip()
            if not new_title:
                raise ValueError("to-do title cannot be empty")
            new_prio = int(existing["priority"] if priority is None else priority)
            if new_prio not in (0, 1, 2):
                raise ValueError("priority must be 0, 1, or 2")

            if clear_project:
                new_proj = None
            elif project_id is not None:
                clean_proj = project_id.strip() or None
                if clean_proj is not None:
                    proj = conn.execute(
                        "SELECT 1 FROM todo_projects WHERE project_id = ?",
                        (clean_proj,),
                    ).fetchone()
                    if proj is None:
                        raise ValueError(f"unknown project {clean_proj}")
                new_proj = clean_proj
            else:
                new_proj = existing["project_id"]

            if clear_due_date:
                new_due = None
            elif due_date is not None:
                new_due = due_date.strip() or None
            else:
                new_due = existing["due_date"]

            if completed is None:
                new_completed = int(existing["completed"])
                new_completed_at = existing["completed_at"]
            else:
                new_completed = 1 if completed else 0
                if new_completed and not existing["completed"]:
                    new_completed_at = stamp
                elif not new_completed:
                    new_completed_at = None
                else:
                    new_completed_at = existing["completed_at"]

            conn.execute(
                """
                UPDATE todo_items
                SET project_id = ?,
                    title = ?,
                    description = ?,
                    execution_instructions = ?,
                    priority = ?,
                    due_date = ?,
                    completed = ?,
                    completed_at = ?,
                    sort_order = ?,
                    updated_at = ?
                WHERE todo_id = ?
                """,
                (
                    new_proj,
                    new_title,
                    existing["description"] if description is None else description,
                    (
                        existing["execution_instructions"]
                        if execution_instructions is None
                        else execution_instructions
                    ),
                    new_prio,
                    new_due,
                    new_completed,
                    new_completed_at,
                    int(existing["sort_order"] if sort_order is None else sort_order),
                    stamp,
                    todo_id,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return self.get_todo_item(todo_id)

    def delete_todo_item(self, todo_id: str) -> bool:
        """Delete a personal to-do item without touching any linked Kanban ticket."""
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "DELETE FROM todo_items WHERE todo_id = ?",
                (todo_id,),
            )
            deleted = cur.rowcount > 0
            conn.execute("COMMIT")
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def reorder_todo_items(
        self,
        ordered_ids: Sequence[str],
        *,
        project_id: str | None = None,
        update_project: bool = False,
        now: datetime | None = None,
    ) -> None:
        conn = self._connect()
        stamp = _iso(_utc(now))
        conn.execute("BEGIN IMMEDIATE")
        try:
            for idx, tid in enumerate(ordered_ids):
                if update_project:
                    conn.execute(
                        """
                        UPDATE todo_items
                        SET sort_order = ?, project_id = ?, updated_at = ?
                        WHERE todo_id = ?
                        """,
                        (idx, project_id, stamp, tid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE todo_items
                        SET sort_order = ?, updated_at = ?
                        WHERE todo_id = ?
                        """,
                        (idx, stamp, tid),
                    )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # Subtasks
    # ------------------------------------------------------------------

    def create_todo_subtask(
        self,
        todo_id: str,
        *,
        title: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("subtask title cannot be empty")
        conn = self._connect()
        stamp = _iso(_utc(now))
        subtask_id = f"sub_{uuid.uuid4().hex[:12]}"
        conn.execute("BEGIN IMMEDIATE")
        try:
            parent = conn.execute(
                "SELECT 1 FROM todo_items WHERE todo_id = ?",
                (todo_id,),
            ).fetchone()
            if parent is None:
                conn.execute("COMMIT")
                return None
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM todo_subtasks WHERE todo_id = ?",
                (todo_id,),
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO todo_subtasks (
                    subtask_id, todo_id, title, completed, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, 0, ?, ?, ?)
                """,
                (subtask_id, todo_id, clean_title, int(max_order) + 1, stamp, stamp),
            )
            conn.execute(
                "UPDATE todo_items SET updated_at = ? WHERE todo_id = ?",
                (stamp, todo_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        row = conn.execute(
            "SELECT * FROM todo_subtasks WHERE subtask_id = ?",
            (subtask_id,),
        ).fetchone()
        return _row_to_subtask(row) if row is not None else None

    def update_todo_subtask(
        self,
        todo_id: str,
        subtask_id: str,
        *,
        title: str | None = None,
        completed: bool | None = None,
        sort_order: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        stamp = _iso(_utc(now))
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM todo_subtasks WHERE subtask_id = ? AND todo_id = ?",
                (subtask_id, todo_id),
            ).fetchone()
            if existing is None:
                conn.execute("COMMIT")
                return None
            new_title = existing["title"] if title is None else title.strip()
            if not new_title:
                raise ValueError("subtask title cannot be empty")
            conn.execute(
                """
                UPDATE todo_subtasks
                SET title = ?, completed = ?, sort_order = ?, updated_at = ?
                WHERE subtask_id = ? AND todo_id = ?
                """,
                (
                    new_title,
                    int(existing["completed"] if completed is None else bool(completed)),
                    int(existing["sort_order"] if sort_order is None else sort_order),
                    stamp,
                    subtask_id,
                    todo_id,
                ),
            )
            conn.execute(
                "UPDATE todo_items SET updated_at = ? WHERE todo_id = ?",
                (stamp, todo_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        row = conn.execute(
            "SELECT * FROM todo_subtasks WHERE subtask_id = ?",
            (subtask_id,),
        ).fetchone()
        return _row_to_subtask(row) if row is not None else None

    def delete_todo_subtask(self, todo_id: str, subtask_id: str) -> bool:
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "DELETE FROM todo_subtasks WHERE subtask_id = ? AND todo_id = ?",
                (subtask_id, todo_id),
            )
            deleted = cur.rowcount > 0
            conn.execute("COMMIT")
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # Board linking & bidirectional status sync
    # ------------------------------------------------------------------

    def link_todo_to_issue(
        self,
        todo_id: str,
        *,
        issue_identifier: str,
        issue_state: str,
        idempotency_key: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        stamp = _iso(_utc(now))
        exec_status = map_issue_state_to_execution_status(issue_state)
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM todo_items WHERE todo_id = ?",
                (todo_id,),
            ).fetchone()
            if existing is None:
                conn.execute("COMMIT")
                return None
            completed = 1 if exec_status == "Completed" else int(existing["completed"])
            completed_at = (
                (existing["completed_at"] or stamp)
                if exec_status == "Completed"
                else existing["completed_at"]
            )
            conn.execute(
                """
                UPDATE todo_items
                SET linked_issue_id = ?,
                    linked_issue_state = ?,
                    execution_status = ?,
                    submission_idempotency_key = COALESCE(?, submission_idempotency_key),
                    completed = ?,
                    completed_at = ?,
                    updated_at = ?
                WHERE todo_id = ?
                """,
                (
                    issue_identifier,
                    issue_state,
                    exec_status,
                    idempotency_key,
                    completed,
                    completed_at,
                    stamp,
                    todo_id,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return self.get_todo_item(todo_id)

    def sync_todo_statuses_from_board(
        self,
        issue_states: Mapping[str, str],
        *,
        running_identifiers: set[str] | None = None,
        now: datetime | None = None,
    ) -> int:
        """Reconcile linked to-do execution statuses against current Kanban board states."""
        running = running_identifiers or set()
        conn = self._connect()
        stamp = _iso(_utc(now))
        updated = 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                """
                SELECT todo_id, linked_issue_id, linked_issue_state, execution_status,
                       completed, completed_at
                FROM todo_items
                WHERE linked_issue_id IS NOT NULL AND linked_issue_id != ''
                """
            ).fetchall()
            for r in rows:
                issue_id = str(r["linked_issue_id"])
                board_state = issue_states.get(issue_id)
                if board_state is None:
                    continue
                new_exec = map_issue_state_to_execution_status(
                    board_state, is_running=(issue_id in running)
                )
                cur_completed = bool(r["completed"])
                cur_completed_at = r["completed_at"]
                new_completed = cur_completed
                new_completed_at = cur_completed_at
                if new_exec == "Completed" and not cur_completed:
                    new_completed = True
                    new_completed_at = stamp
                elif new_exec == "Failed" and cur_completed and str(r["execution_status"]) != "Failed":
                    new_completed = False
                    new_completed_at = None

                if (
                    str(r["linked_issue_state"] or "") != board_state
                    or str(r["execution_status"] or "") != new_exec
                    or new_completed != cur_completed
                ):
                    conn.execute(
                        """
                        UPDATE todo_items
                        SET linked_issue_state = ?,
                            execution_status = ?,
                            completed = ?,
                            completed_at = ?,
                            updated_at = ?
                        WHERE todo_id = ?
                        """,
                        (
                            board_state,
                            new_exec,
                            1 if new_completed else 0,
                            new_completed_at,
                            stamp,
                            str(r["todo_id"]),
                        ),
                    )
                    updated += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return updated
