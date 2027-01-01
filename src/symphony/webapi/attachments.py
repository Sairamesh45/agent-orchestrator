"""Host-owned task attachment store (PDFs, docs, images) under `.symphony/attachments/`."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..artifacts import sanitize_artifact_name, valid_identifier
from ..workflow.mutate import WorkflowMutationError

MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024  # 15 MiB per file
MAX_ATTACHMENTS_PER_UPLOAD = 10

_INLINE_TYPES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "text/plain",
        "text/markdown",
        "text/csv",
    }
)


def attachments_dir(workflow_dir: Path, identifier: str) -> Path:
    if not valid_identifier(identifier):
        raise WorkflowMutationError(f"invalid issue identifier {identifier!r}")
    return workflow_dir / ".symphony" / "attachments" / identifier


def _read_index(root: Path) -> list[dict[str, Any]]:
    idx_path = root / "index.json"
    if not idx_path.is_file():
        return []
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict) and isinstance(x.get("name"), str)]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _write_index(root: Path, entries: list[dict[str, Any]]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    idx_path = root / "index.json"
    fd, tmp_name = tempfile.mkstemp(prefix=".idx-", suffix=".tmp", dir=str(root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh, indent=2)
        os.replace(tmp_name, idx_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def list_attachments(workflow_dir: Path, identifier: str) -> list[dict[str, Any]]:
    root = attachments_dir(workflow_dir, identifier)
    files_dir = root / "files"
    entries = _read_index(root)
    result: list[dict[str, Any]] = []
    for entry in entries:
        name = entry["name"]
        if (files_dir / name).is_file():
            result.append(
                {
                    **entry,
                    "url": f"/api/v1/issues/{identifier}/attachments/{name}",
                    "inline": entry.get("content_type") in _INLINE_TYPES,
                }
            )
    return result


def save_attachments(
    workflow_dir: Path,
    identifier: str,
    files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(files, list) or not files:
        raise WorkflowMutationError("files must be a non-empty list")
    if len(files) > MAX_ATTACHMENTS_PER_UPLOAD:
        raise WorkflowMutationError(
            f"cannot upload more than {MAX_ATTACHMENTS_PER_UPLOAD} files at once"
        )

    root = attachments_dir(workflow_dir, identifier)
    files_dir = root / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    existing = {e["name"]: e for e in _read_index(root)}
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    saved: list[dict[str, Any]] = []

    for item in files:
        if not isinstance(item, dict):
            raise WorkflowMutationError("each file entry must be an object")
        raw_name = item.get("name")
        raw_b64 = item.get("data_base64")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise WorkflowMutationError("file name is required")
        if not isinstance(raw_b64, str) or not raw_b64:
            raise WorkflowMutationError(f"data_base64 is required for {raw_name!r}")

        # Strip optional data:...;base64, prefix
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            payload = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WorkflowMutationError(
                f"invalid base64 payload for {raw_name!r}"
            ) from exc

        if len(payload) > MAX_ATTACHMENT_BYTES:
            raise WorkflowMutationError(
                f"{raw_name!r} exceeds {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB limit"
            )

        safe_name = sanitize_artifact_name(raw_name)
        if not safe_name:
            raise WorkflowMutationError(f"invalid file name {raw_name!r}")

        target = files_dir / safe_name
        # Ensure unique filename if a different file with same name already exists
        sha256 = hashlib.sha256(payload).hexdigest()
        if target.exists() and existing.get(safe_name, {}).get("sha256") != sha256:
            stem = Path(safe_name).stem
            suffix = Path(safe_name).suffix
            counter = 1
            while (files_dir / f"{stem}_{counter}{suffix}").exists():
                counter += 1
            safe_name = f"{stem}_{counter}{suffix}"
            target = files_dir / safe_name

        target.write_bytes(payload)
        guessed, _ = mimetypes.guess_type(safe_name)
        raw_ct = item.get("content_type")
        content_type = (
            raw_ct.strip()
            if isinstance(raw_ct, str) and "/" in raw_ct
            else (guessed or "application/octet-stream")
        )
        record = {
            "name": safe_name,
            "size_bytes": len(payload),
            "content_type": content_type,
            "sha256": sha256,
            "uploaded_at": now_iso,
        }
        existing[safe_name] = record
        saved.append(
            {
                **record,
                "url": f"/api/v1/issues/{identifier}/attachments/{safe_name}",
                "inline": content_type in _INLINE_TYPES,
            }
        )

    _write_index(root, list(existing.values()))
    return saved


def resolve_attachment(
    workflow_dir: Path, identifier: str, name: str
) -> tuple[Path, dict[str, Any]] | None:
    safe_name = sanitize_artifact_name(name)
    if not safe_name or safe_name != name:
        return None
    root = attachments_dir(workflow_dir, identifier)
    target = root / "files" / safe_name
    if not target.is_file():
        return None
    entries = {e["name"]: e for e in _read_index(root)}
    record = entries.get(safe_name) or {
        "name": safe_name,
        "content_type": mimetypes.guess_type(safe_name)[0] or "application/octet-stream",
    }
    return target, record


def delete_attachment(workflow_dir: Path, identifier: str, name: str) -> bool:
    safe_name = sanitize_artifact_name(name)
    if not safe_name or safe_name != name:
        return False
    root = attachments_dir(workflow_dir, identifier)
    target = root / "files" / safe_name
    entries = _read_index(root)
    new_entries = [e for e in entries if e["name"] != safe_name]
    removed = False
    if target.is_file():
        target.unlink()
        removed = True
    if len(new_entries) != len(entries):
        _write_index(root, new_entries)
        removed = True
    return removed
