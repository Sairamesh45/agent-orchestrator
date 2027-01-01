"""Mocked integration tests for Phase 3 Telegram remote control & notifications.

Zero live Telegram API calls and zero Codex/AGY quota consumed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from symphony.notifications.telegram import (
    TelegramBot,
    TelegramConfig,
    TelegramNotifier,
    _mask_token,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeClient:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.gets: list[str] = []
        self.fail_next_post = False
        self.get_map: dict[str, dict[str, Any]] = {}
        self.post_map: dict[str, tuple[int, dict[str, Any]]] = {}

    def post(self, url: str, json: dict[str, Any] | None = None) -> _FakeResponse:
        if self.fail_next_post:
            self.fail_next_post = False
            raise RuntimeError("simulated network disconnect")
        self.posts.append((url, json or {}))
        for suffix, (code, body) in self.post_map.items():
            if url.endswith(suffix):
                return _FakeResponse(code, body)
        return _FakeResponse(200, {"ok": True, "result": []})

    def get(self, url: str) -> _FakeResponse:
        self.gets.append(url)
        for suffix, body in self.get_map.items():
            if url.endswith(suffix):
                return _FakeResponse(200, body)
        return _FakeResponse(404, {})


def _cfg(tmp_path: Path) -> TelegramConfig:
    return TelegramConfig(
        bot_token="123456:SECRET_TOKEN_ABC",
        allowed_user_id=424242,
        symphony_api_url="http://127.0.0.1:19999",
        state_path=tmp_path / "telegram_state.json",
    )


def test_unauthorized_user_and_chat_are_rejected(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _FakeClient()
    bot = TelegramBot(cfg, http_client=client)  # type: ignore[arg-type]

    # Wrong user_id
    assert bot.handle_update({"message": {"from": {"id": 999}, "chat": {"id": 424242}, "text": "/tasks"}}) is False
    # Wrong chat_id (e.g., group chat)
    assert bot.handle_update({"message": {"from": {"id": 424242}, "chat": {"id": -1001}, "text": "/tasks"}}) is False
    assert client.posts == []


def test_token_is_redacted_and_never_leaked(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert "SECRET_TOKEN_ABC" not in _mask_token(f"err https://api.telegram.org/bot{cfg.bot_token}/send", cfg.bot_token)


def test_new_task_wizard_and_approval_cancel_flows(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _FakeClient()
    client.post_map["/api/v1/issues"] = (201, {"identifier": "TASK-99"})
    client.post_map["/api/v1/TASK-99/confirm-done"] = (200, {"ok": True})
    client.post_map["/api/v1/TASK-99/pause"] = (200, {"ok": True})
    client.get_map["/api/v1/board"] = {
        "issues": [{"identifier": "TASK-99", "state": "Human Review", "title": "Demo task", "agent_kind": "agy", "labels": ["profile:simple"]}]
    }
    client.get_map["/api/v1/providers"] = {
        "providers": [{"name": "Antigravity CLI", "auth_status": "Authenticated", "rate_limits": {"windows": [{"label": "Five Hour Limit Remaining", "remaining_percent": 71, "reset_at": "2026-12-25T18:48:03Z"}]}}],
        "recommended_auto_provider": "agy",
    }
    bot = TelegramBot(cfg, http_client=client)  # type: ignore[arg-type]

    def send(text: str) -> None:
        assert bot.handle_update({"message": {"from": {"id": 424242}, "chat": {"id": 424242}, "text": text}}) is True

    send("/help")
    send("/new")
    send("Build CLI tool")
    send("Simple helper script")
    send("agy")
    send("simple")
    assert any(url.endswith("/api/v1/issues") and body["agent_kind"] == "agy" for url, body in client.posts)

    send("/tasks")
    send("/status TASK-99")
    send("/usage")
    send("/approve TASK-99")
    bot.handle_update({"callback_query": {"id": "cb1", "from": {"id": 424242}, "message": {"chat": {"id": 424242}}, "data": "confirm_approve:TASK-99"}})
    assert any(url.endswith("/api/v1/TASK-99/confirm-done") for url, _ in client.posts)

    send("/cancel TASK-99")
    bot.handle_update({"callback_query": {"id": "cb2", "from": {"id": 424242}, "message": {"chat": {"id": 424242}}, "data": "confirm_cancel:TASK-99"}})
    assert any(url.endswith("/api/v1/TASK-99/pause") for url, _ in client.posts)


def test_notification_dedupe_and_api_failure_isolation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _FakeClient()
    notifier = TelegramNotifier(cfg, http_client=client)  # type: ignore[arg-type]

    # Network failure must NOT raise and must NOT mark event as sent.
    client.fail_next_post = True
    assert notifier.notify_event(kind="done", task_id="TASK-4", message="Completed!") is False

    # Retry after recovery succeeds once, then duplicate is suppressed.
    assert notifier.notify_event(kind="done", task_id="TASK-4", message="Completed!") is True
    assert notifier.notify_event(kind="done", task_id="TASK-4", message="Completed!") is False
    assert len(client.posts) == 1


def test_offset_persistence_prevents_duplicate_updates_after_restart(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _FakeClient()
    bot1 = TelegramBot(cfg, http_client=client)  # type: ignore[arg-type]
    bot1._save_offset(50)

    # New instance simulating restart skips update_id <= 50.
    client.post_map["/getUpdates"] = (
        200,
        {
            "ok": True,
            "result": [
                {"update_id": 50, "message": {"from": {"id": 424242}, "chat": {"id": 424242}, "text": "/help"}},
                {"update_id": 51, "message": {"from": {"id": 424242}, "chat": {"id": 424242}, "text": "/help"}},
            ],
        },
    )
    bot2 = TelegramBot(cfg, http_client=client)  # type: ignore[arg-type]
    assert bot2.poll_once() == 1
    assert bot2._load_offset() == 51


def test_load_env_file_and_telegram_service_singleton_lifecycle(tmp_path: Path, monkeypatch) -> None:
    import time
    from symphony.notifications.telegram import TelegramService, load_env_file

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\nTEST_TG_KEY='hello'\nTEST_TG_NUM=42\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TEST_TG_KEY", raising=False)
    monkeypatch.delenv("TEST_TG_NUM", raising=False)
    assert load_env_file(env_file) == 2

    cfg = _cfg(tmp_path)
    client = _FakeClient()
    svc1 = TelegramService(cfg, http_client=client, base_backoff_s=0.05, max_backoff_s=0.2)  # type: ignore[arg-type]
    svc2 = TelegramService(cfg, http_client=client, base_backoff_s=0.05, max_backoff_s=0.2)  # type: ignore[arg-type]
    try:
        assert svc1.start() is True
        # Singleton guard prevents a second concurrent poller.
        assert svc2.start() is False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not svc1.status()["connected"]:
            time.sleep(0.05)
        st = svc1.status()
        assert st["connected"] is True
        assert st["last_successful_poll_at"] is not None
        assert "SECRET_TOKEN_ABC" not in str(st)
    finally:
        svc1.stop(timeout_s=2.0)
    assert svc1.status()["connected"] is False
