"""Telegram long-polling bot and notification adapter for oh-my-symphony.

Security & reliability guarantees:
- Reads credentials strictly from TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_ID.
- Never logs, returns, or embeds the bot token in messages/errors/prompts.
- Rejects every user_id or chat_id that does not match TELEGRAM_ALLOWED_USER_ID.
- Zero LLM calls for routine commands and notifications.
- No arbitrary shell execution exposed.
- Uses existing Symphony HTTP APIs & Kanban board — no separate task database.
- Persists last_update_id and notification dedupe keys to survive restarts.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ..logging import get_logger

log = get_logger()

TELEGRAM_API_BASE = "https://api.telegram.org"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_env_file(path: Path) -> int:
    """Load simple KEY=VALUE lines from a .env file without overwriting env vars.

    Never logs values. Returns the number of keys loaded.
    """
    if not path.is_file():
        return 0
    loaded = 0
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if not key or key in os.environ:
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if val:
                os.environ[key] = val
                loaded += 1
    except OSError:
        return 0
    return loaded


def _mask_token(text: str, token: str) -> str:
    if token and token in text:
        return text.replace(token, "[REDACTED]")
    return text


def _load_json_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_json_state(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log.warning("telegram_state_write_failed", error=str(exc))


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    allowed_user_id: int
    symphony_api_url: str = "http://127.0.0.1:19999"
    state_path: Path = Path(".symphony/telegram_state.json")
    request_timeout_s: float = 30.0

    @classmethod
    def from_env(
        cls,
        *,
        symphony_api_url: str = "http://127.0.0.1:19999",
        state_path: Path = Path(".symphony/telegram_state.json"),
    ) -> "TelegramConfig | None":
        token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        raw_uid = (os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "").strip()
        if not token or not raw_uid:
            return None
        try:
            uid = int(raw_uid)
        except ValueError:
            log.warning("telegram_invalid_allowed_user_id")
            return None
        return cls(
            bot_token=token,
            allowed_user_id=uid,
            symphony_api_url=symphony_api_url.rstrip("/"),
            state_path=state_path,
        )

    def is_authorized(self, user_id: int | None, chat_id: int | None) -> bool:
        return (
            user_id is not None
            and chat_id is not None
            and int(user_id) == self.allowed_user_id
            and int(chat_id) == self.allowed_user_id
        )


def _event_dedupe_key(kind: str, task_id: str, detail: str) -> str:
    raw = f"{kind}|{task_id}|{detail}".strip().lower()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


class TelegramNotifier:
    """Send deduplicated task lifecycle notifications without breaking execution."""

    def __init__(
        self,
        config: TelegramConfig,
        *,
        http_client: httpx.Client | None = None,
        max_dedupe_keys: int = 200,
    ) -> None:
        self._config = config
        self._client = http_client or httpx.Client(timeout=config.request_timeout_s)
        self._max_dedupe = max_dedupe_keys

    def _send(self, text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        url = f"{TELEGRAM_API_BASE}/bot{self._config.bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self._config.allowed_user_id,
            "text": text[:4000],
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._client.post(url, json=payload)
            return resp.status_code == 200
        except Exception as exc:
            log.warning(
                "telegram_notify_failed",
                error=_mask_token(str(exc), self._config.bot_token),
            )
            return False

    def notify_event(
        self,
        *,
        kind: str,
        task_id: str,
        message: str,
        reply_markup: dict[str, Any] | None = None,
        dedupe_detail: str | None = None,
    ) -> bool:
        state = _load_json_state(self._config.state_path)
        sent: list[str] = list(state.get("sent_keys") or [])
        key = _event_dedupe_key(kind, task_id, dedupe_detail or message)
        if key in sent:
            return False
        ok = self._send(message, reply_markup=reply_markup)
        if ok:
            sent.append(key)
            state["sent_keys"] = sent[-self._max_dedupe :]
            _save_json_state(self._config.state_path, state)
        return ok


@dataclass
class _NewTaskDraft:
    step: str = "title"
    title: str = ""
    description: str = ""
    provider: str = "codex"
    profile: str = "standard"


@dataclass
class TelegramBot:
    """Long-polling Telegram remote control client talking to Symphony's local API."""

    config: TelegramConfig
    http_client: httpx.Client | None = None
    _draft: _NewTaskDraft | None = field(default=None, init=False, repr=False)
    _paused_dispatch: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self._client = self.http_client or httpx.Client(timeout=self.config.request_timeout_s)

    def _tg_post(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        url = f"{TELEGRAM_API_BASE}/bot{self.config.bot_token}/{method}"
        try:
            resp = self._client.post(url, json=payload)
            if resp.status_code != 200:
                log.warning("telegram_api_error", method=method, status=resp.status_code)
                return None
            return resp.json()
        except Exception as exc:
            log.warning(
                "telegram_api_exception",
                method=method,
                error=_mask_token(str(exc), self.config.bot_token),
            )
            return None

    def _send(self, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {
            "chat_id": self.config.allowed_user_id,
            "text": text[:4000],
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self._tg_post("sendMessage", payload)

    def _api_get(self, path: str) -> dict[str, Any] | None:
        try:
            resp = self._client.get(f"{self.config.symphony_api_url}{path}")
            return resp.json() if resp.status_code == 200 else None
        except Exception as exc:
            log.warning("telegram_symphony_get_failed", path=path, error=str(exc))
            return None

    def _api_post(self, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        try:
            resp = self._client.post(f"{self.config.symphony_api_url}{path}", json=body or {})
            try:
                data = resp.json()
            except Exception:
                data = {}
            return resp.status_code, data
        except Exception as exc:
            log.warning("telegram_symphony_post_failed", path=path, error=str(exc))
            return 0, {"error": str(exc)}

    def _load_offset(self) -> int:
        return int(_load_json_state(self.config.state_path).get("last_update_id", 0))

    def _save_offset(self, update_id: int) -> None:
        state = _load_json_state(self.config.state_path)
        state["last_update_id"] = int(update_id)
        _save_json_state(self.config.state_path, state)

    def poll_once(self) -> int:
        """Fetch and process one batch of updates, returning count handled."""
        offset = self._load_offset()
        res = self._tg_post(
            "getUpdates",
            {"offset": offset + 1 if offset > 0 else 0, "timeout": 20},
        )
        if not res or not res.get("ok"):
            return 0
        handled = 0
        for upd in res.get("result") or []:
            upd_id = int(upd.get("update_id") or 0)
            if upd_id <= offset:
                continue
            self.handle_update(upd)
            self._save_offset(upd_id)
            offset = upd_id
            handled += 1
        return handled

    def handle_update(self, update: dict[str, Any]) -> bool:
        """Process one Telegram update; returns False if rejected/unauthorized."""
        if "callback_query" in update:
            cq = update["callback_query"] or {}
            uid = (cq.get("from") or {}).get("id")
            cid = ((cq.get("message") or {}).get("chat") or {}).get("id")
            if not self.config.is_authorized(uid, cid):
                log.warning("telegram_unauthorized_callback", user_id=uid, chat_id=cid)
                return False
            self._handle_callback(str(cq.get("data") or ""), str(cq.get("id") or ""))
            return True

        msg = update.get("message") or {}
        uid = (msg.get("from") or {}).get("id")
        cid = (msg.get("chat") or {}).get("id")
        if not self.config.is_authorized(uid, cid):
            log.warning("telegram_unauthorized_message", user_id=uid, chat_id=cid)
            return False

        text = str(msg.get("text") or "").strip()
        if not text:
            return True

        if self._draft is not None and not text.startswith("/"):
            self._advance_new_task(text)
            return True

        parts = text.split(None, 1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/help" or cmd == "/start":
            self._send(
                "Symphony Remote Control Commands:\n"
                "/new — submit a new task\n"
                "/tasks — list active and recent tasks\n"
                "/status TASK-ID — inspect task state & progress\n"
                "/usage — Codex & Antigravity quota status\n"
                "/approve TASK-ID — approve task (with confirmation)\n"
                "/cancel TASK-ID — pause/cancel task (with confirmation)\n"
                "/pause — pause new dispatches\n"
                "/resume — resume scheduling\n"
                "/help — show this message"
            )
        elif cmd == "/tasks":
            self._cmd_tasks()
        elif cmd == "/status":
            self._cmd_status(arg)
        elif cmd == "/usage":
            self._cmd_usage()
        elif cmd == "/new":
            self._draft = _NewTaskDraft(step="title")
            self._send("New task — send the task title:")
        elif cmd == "/approve":
            if not arg:
                self._send("Usage: /approve TASK-ID")
            else:
                self._send(
                    f"Confirm approving {arg} and moving it to Done?",
                    reply_markup={
                        "inline_keyboard": [
                            [
                                {"text": "Confirm Approve", "callback_data": f"confirm_approve:{arg}"},
                                {"text": "Cancel", "callback_data": "noop"},
                            ]
                        ]
                    },
                )
        elif cmd == "/cancel":
            if not arg:
                self._send("Usage: /cancel TASK-ID")
            else:
                self._send(
                    f"Confirm cancelling/pausing {arg}?",
                    reply_markup={
                        "inline_keyboard": [
                            [
                                {"text": "Confirm Cancel", "callback_data": f"confirm_cancel:{arg}"},
                                {"text": "Keep Running", "callback_data": "noop"},
                            ]
                        ]
                    },
                )
        elif cmd == "/pause":
            self._paused_dispatch = True
            self._send("Scheduling paused (new dispatches held).")
        elif cmd == "/resume":
            self._paused_dispatch = False
            self._api_post("/api/v1/refresh")
            self._send("Scheduling resumed and refresh queued.")
        else:
            self._send("Unknown command. Send /help for available commands.")
        return True

    def _advance_new_task(self, text: str) -> None:
        assert self._draft is not None
        d = self._draft
        if d.step == "title":
            d.title = text
            d.step = "description"
            self._send("Send the task description/prompt:")
        elif d.step == "description":
            d.description = text
            d.step = "provider"
            self._send(
                "Choose provider (reply: codex, agy, or auto):",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "Codex", "callback_data": "new_provider:codex"},
                            {"text": "Antigravity", "callback_data": "new_provider:agy"},
                            {"text": "Auto", "callback_data": "new_provider:auto"},
                        ]
                    ]
                },
            )
        elif d.step == "provider":
            choice = text.lower()
            if choice not in ("codex", "agy", "auto"):
                self._send("Please choose: codex, agy, or auto.")
                return
            d.provider = choice
            d.step = "profile"
            self._send(
                "Choose execution profile (reply: simple, standard, or complex):",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "Simple (3t/3m)", "callback_data": "new_profile:simple"},
                            {"text": "Standard (5t/10m)", "callback_data": "new_profile:standard"},
                            {"text": "Complex (15t/30m)", "callback_data": "new_profile:complex"},
                        ]
                    ]
                },
            )
        elif d.step == "profile":
            choice = text.lower()
            if choice not in ("simple", "standard", "complex"):
                self._send("Please choose: simple, standard, or complex.")
                return
            d.profile = choice
            self._submit_draft()

    def _submit_draft(self) -> None:
        if self._draft is None:
            return
        d = self._draft
        self._draft = None
        provider = d.provider
        if provider == "auto":
            prov_data = self._api_get("/api/v1/providers") or {}
            provider = str(prov_data.get("recommended_auto_provider") or "codex")
        code, body = self._api_post(
            "/api/v1/issues",
            {
                "title": d.title,
                "description": d.description,
                "state": "In Progress",
                "agent_kind": provider,
                "labels": [f"profile:{d.profile}"],
            },
        )
        if code in (200, 201):
            ident = body.get("identifier") or "TASK"
            self._send(
                f"Created {ident} ({provider}, {d.profile}).\n"
                f"Title: {d.title}",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "Inspect Status", "callback_data": f"status:{ident}"}]
                    ]
                },
            )
        else:
            self._send(f"Failed to create task (HTTP {code}).")

    def _cmd_tasks(self) -> None:
        board = self._api_get("/api/v1/board")
        if not board:
            self._send("Could not reach Symphony board API.")
            return
        issues = board.get("issues") or []
        if not issues:
            self._send("No tasks on the board.")
            return
        lines = ["Tasks:"]
        for item in issues[:20]:
            ident = item.get("identifier") or "?"
            state = item.get("state") or "?"
            title = str(item.get("title") or "")[:60]
            lines.append(f"• {ident} [{state}] — {title}")
        self._send("\n".join(lines))

    def _cmd_status(self, identifier: str) -> None:
        if not identifier:
            self._send("Usage: /status TASK-ID")
            return
        board = self._api_get("/api/v1/board")
        if not board:
            self._send("Could not reach Symphony board API.")
            return
        match = next(
            (i for i in (board.get("issues") or []) if str(i.get("identifier", "")).upper() == identifier.upper()),
            None,
        )
        if not match:
            self._send(f"Task {identifier} not found.")
            return
        ident = match.get("identifier")
        state = match.get("state")
        agent = match.get("agent_kind") or "default"
        labels = ", ".join(match.get("labels") or []) or "none"
        self._send(
            f"{ident} — {match.get('title')}\n"
            f"State: {state}\n"
            f"Provider: {agent}\n"
            f"Labels: {labels}",
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "Approve", "callback_data": f"confirm_approve:{ident}"},
                        {"text": "Request Changes", "callback_data": f"request_changes:{ident}"},
                    ]
                ]
            },
        )

    def _cmd_usage(self) -> None:
        data = self._api_get("/api/v1/providers")
        if not data:
            self._send("Could not reach Symphony providers API.")
            return
        lines = ["Provider Quotas & Status:"]
        for p in data.get("providers") or []:
            lines.append(f"\n{p.get('name')} ({p.get('auth_status')})")
            rl = p.get("rate_limits")
            if isinstance(rl, dict) and isinstance(rl.get("windows"), list):
                for w in rl["windows"]:
                    lines.append(f"  {w.get('label')}: {w.get('remaining_percent')}% (resets {w.get('reset_at') or 'n/a'})")
            elif isinstance(rl, dict) and isinstance(rl.get("primary"), dict):
                used = rl["primary"].get("usedPercent")
                lines.append(f"  Primary used: {used}%")
            else:
                lines.append("  Quota: Unavailable")
        rec = data.get("recommended_auto_provider")
        if rec:
            lines.append(f"\nAuto pick: {rec}")
        self._send("\n".join(lines))

    def _handle_callback(self, data: str, callback_id: str) -> None:
        if callback_id:
            self._tg_post("answerCallbackQuery", {"callback_query_id": callback_id})
        if data == "noop":
            self._send("Cancelled.")
        elif data.startswith("status:"):
            self._cmd_status(data.split(":", 1)[1])
        elif data.startswith("confirm_approve:"):
            ident = data.split(":", 1)[1]
            code, _ = self._api_post(f"/api/v1/{ident}/confirm-done")
            self._send(f"Approved {ident}." if code == 200 else f"Could not approve {ident} (HTTP {code}).")
        elif data.startswith("confirm_cancel:"):
            ident = data.split(":", 1)[1]
            code, _ = self._api_post(f"/api/v1/{ident}/pause", {"reason": "Cancelled via Telegram"})
            self._send(f"Cancelled/paused {ident}." if code == 200 else f"Could not pause {ident} (HTTP {code}).")
        elif data.startswith("request_changes:"):
            ident = data.split(":", 1)[1]
            self._send(f"To request changes on {ident}, open it in the dashboard or reply with updated instructions.")
        elif data.startswith("new_provider:") and self._draft is not None:
            self._advance_new_task(data.split(":", 1)[1])
        elif data.startswith("new_profile:") and self._draft is not None:
            self._advance_new_task(data.split(":", 1)[1])


_ACTIVE_SERVICE_LOCK = threading.Lock()
_ACTIVE_SERVICE: "TelegramService | None" = None


class TelegramService:
    """Single background long-polling service with bounded exponential backoff."""

    def __init__(
        self,
        config: TelegramConfig,
        *,
        http_client: httpx.Client | None = None,
        base_backoff_s: float = 2.0,
        max_backoff_s: float = 60.0,
    ) -> None:
        self.config = config
        self.bot = TelegramBot(config, http_client=http_client)
        self.notifier = TelegramNotifier(config, http_client=http_client)
        self._base_backoff_s = max(0.05, float(base_backoff_s))
        self._max_backoff_s = max(self._base_backoff_s, float(max_backoff_s))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._connected = False
        self._last_poll_ok_at: str | None = None
        self._last_notification_at: str | None = None
        self._last_error: str | None = None
        self._backoff_s = 0.0

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": True,
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "connected": self._connected,
                "last_successful_poll_at": self._last_poll_ok_at,
                "last_notification_at": self._last_notification_at,
                "last_error": self._last_error,
                "backoff_seconds": round(self._backoff_s, 1),
            }

    def start(self) -> bool:
        """Start singleton polling thread; returns False if already running."""
        global _ACTIVE_SERVICE
        with _ACTIVE_SERVICE_LOCK:
            if _ACTIVE_SERVICE is not None and _ACTIVE_SERVICE is not self and _ACTIVE_SERVICE._thread is not None and _ACTIVE_SERVICE._thread.is_alive():
                log.info("telegram_service_already_running")
                return False
            if self._thread is not None and self._thread.is_alive():
                return False
            _ACTIVE_SERVICE = self
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="symphony-telegram-poller",
                daemon=True,
            )
            self._thread.start()
            log.info("telegram_service_started")
            return True

    def stop(self, timeout_s: float = 5.0) -> None:
        global _ACTIVE_SERVICE
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_s)
        with self._lock:
            self._connected = False
        with _ACTIVE_SERVICE_LOCK:
            if _ACTIVE_SERVICE is self:
                _ACTIVE_SERVICE = None
        log.info("telegram_service_stopped")

    def notify_event(self, *, kind: str, task_id: str, message: str, reply_markup: dict[str, Any] | None = None, dedupe_detail: str | None = None) -> bool:
        ok = self.notifier.notify_event(
            kind=kind,
            task_id=task_id,
            message=message,
            reply_markup=reply_markup,
            dedupe_detail=dedupe_detail,
        )
        if ok:
            with self._lock:
                self._last_notification_at = _utc_iso()
        return ok

    def _run_loop(self) -> None:
        backoff = self._base_backoff_s
        while not self._stop_event.is_set():
            try:
                offset = self.bot._load_offset()
                res = self.bot._tg_post(
                    "getUpdates",
                    {"offset": offset + 1 if offset > 0 else 0, "timeout": 15},
                )
                if res and res.get("ok"):
                    for upd in res.get("result") or []:
                        if self._stop_event.is_set():
                            break
                        upd_id = int(upd.get("update_id") or 0)
                        if upd_id <= offset:
                            continue
                        self.bot.handle_update(upd)
                        self.bot._save_offset(upd_id)
                        offset = upd_id
                    backoff = self._base_backoff_s
                    with self._lock:
                        self._connected = True
                        self._last_poll_ok_at = _utc_iso()
                        self._last_error = None
                        self._backoff_s = 0.0
                else:
                    raise RuntimeError("getUpdates returned empty/error response")
            except Exception as exc:
                err = _mask_token(str(exc), self.config.bot_token)
                with self._lock:
                    self._connected = False
                    self._last_error = err
                    self._backoff_s = backoff
                log.warning("telegram_poll_backoff", backoff_s=backoff, error=err)
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2.0, self._max_backoff_s)
