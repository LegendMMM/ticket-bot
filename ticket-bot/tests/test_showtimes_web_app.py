from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import sys
import threading
import time

import pytest

from showtimes_bot import web_app


CONFIG_TEXT = """\
event:
  name: ShowTimes Test
  url: https://www.showtimes.com.tw/ticketing
  ticket_count: 1
showtimes:
  manual_seat_selection: true
  skip_concessions: true
  takeover:
    enabled: true
    debug_port: 9333
    page_url_substring: showtimes.com.tw/ticketing
session:
  name: showtimes-test
  user_data_dir: ./showtimes_bot/chrome_profile
"""


def _make_app(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(CONFIG_TEXT, encoding="utf-8")
    app = web_app.create_app(str(config_path))
    app.config["TESTING"] = True
    return app


def _wait_for_worker(app, timeout: float = 2.0) -> None:
    deadline = time.time() + timeout
    while app.bot_state["running"] and time.time() < deadline:
        time.sleep(0.01)
    assert app.bot_state["running"] is False
    if app.bot_thread:
        app.bot_thread.join(timeout=timeout)
        assert not app.bot_thread.is_alive()


@pytest.fixture(autouse=True)
def _avoid_live_showtime_reads(monkeypatch):
    async def no_current_showtimes(**_kwargs):
        return []

    monkeypatch.setattr(web_app, "read_showtime_options", no_current_showtimes)


def test_status_loads_dedicated_env_without_exposing_webhook(tmp_path):
    secret = "https://discord.com/api/webhooks/private-token"
    mention_id = "123456789012345678"
    (tmp_path / ".env").write_text(
        f"DISCORD_WEBHOOK_URL={secret}\nDISCORD_MENTION_USER_ID={mention_id}\n",
        encoding="utf-8",
    )
    app = _make_app(tmp_path)

    payload = app.test_client().get("/api/status").get_json()

    assert payload["discord_configured"] is True
    assert payload["discord_test_status"] == "not_tested"
    assert secret not in str(payload)
    assert mention_id not in str(payload)
    assert "discord_webhook_url" not in payload


def test_log_formatter_redacts_webhook_from_messages_and_exceptions():
    secret = "https://discord.com/api/webhooks/example-id/private-token"
    formatter = web_app._SecretRedactingFormatter("%(levelname)s %(message)s")
    message_record = logging.LogRecord(
        name="httpx",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="HTTP Request: POST %s",
        args=(secret,),
        exc_info=None,
    )
    message = formatter.format(message_record)

    try:
        raise RuntimeError(f"request failed for {secret}")
    except RuntimeError:
        exception_record = logging.LogRecord(
            name="showtimes",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Discord delivery failed",
            args=(),
            exc_info=sys.exc_info(),
        )
    exception = formatter.format(exception_record)

    assert secret not in message
    assert secret not in exception
    assert "private-token" not in message
    assert "private-token" not in exception
    assert "<redacted-discord-webhook>" in message
    assert "<redacted-discord-webhook>" in exception


def test_index_describes_confirm_order_as_the_completion_boundary(tmp_path):
    app = _make_app(tmp_path)

    response = app.test_client().get("/")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "抵達確認訂單頁就停止點擊，網址穩定 3 秒後通知完成" in body
    assert "送出訂單與付款全部由你手動完成" in body
    assert "已抵達確認訂單頁" in body
    assert "流程通知" in body


def test_index_has_persistent_timing_control_panel(tmp_path):
    app = _make_app(tmp_path)

    body = app.test_client().get("/").get_data(as_text=True)

    assert "重試秒數設定" in body
    assert "showtimes_takeover_timing_seconds_v1" in body
    assert "showtimes_takeover_timing_seconds_v2" in body
    for field_name in web_app.SHOWTIMES_TIMING_DEFAULTS:
        assert f'id="{field_name}"' in body
        assert f"{field_name}:" in body


def test_index_exposes_four_seat_modes_and_anchor_validation(tmp_path):
    app = _make_app(tmp_path)

    body = app.test_client().get("/").get_data(as_text=True)

    for mode in ("manual", "center_auto", "center_anchor", "top_right"):
        assert f'value="{mode}"' in body
    assert 'id="seat_anchor"' in body
    assert "4排8號" in body
    assert "validateSeatSelection" in body


def test_discord_toggle_persists_and_suppresses_failure_and_test(monkeypatch, tmp_path):
    async def forbidden_send(**_kwargs):
        raise AssertionError("Notifications disabled")

    monkeypatch.setattr(web_app, "send_discord", forbidden_send)
    app = _make_app(tmp_path)
    client = app.test_client()
    assert client.post("/api/notifications/discord/enabled", json={"enabled": False}).status_code == 200
    assert client.get("/api/status").get_json()["discord_enabled"] is False
    assert web_app.create_app(str(tmp_path / "config.yaml")).bot_state["discord_enabled"] is False
    assert client.post("/api/start", json=[]).status_code == 400
    assert app.bot_state["discord_notification_status"] == "disabled"
    assert client.post("/api/notifications/discord", json={}).status_code == 400
    assert client.post("/api/notifications/discord/enabled", json={"enabled": True}).status_code == 200
    assert client.get("/api/status").get_json()["discord_enabled"] is True


def test_configure_discord_tests_persists_and_redacts(monkeypatch, tmp_path):
    calls = []

    async def fake_send_discord(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    app = _make_app(tmp_path)
    secret = "https://discord.com/api/webhooks/new-secret"

    response = app.test_client().post(
        "/api/notifications/discord",
        json={"webhook_url": secret},
    )
    payload = response.get_json()

    assert response.status_code == 200
    assert payload == {"persistent": True, "status": "configured", "test_sent": True}
    assert secret not in response.get_data(as_text=True)
    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        f"DISCORD_WEBHOOK_URL={secret}\n"
    )
    assert calls[0]["platform"] == "showtimes"
    status = app.test_client().get("/api/status").get_json()
    assert status["discord_configured"] is True
    assert status["discord_test_status"] == "sent"
    assert secret not in str(status)


def test_configure_discord_rejects_invalid_url_without_echo(tmp_path):
    app = _make_app(tmp_path)
    secret = "https://example.com/private-hook"

    response = app.test_client().post(
        "/api/notifications/discord",
        json={"webhook_url": secret},
    )

    assert response.status_code == 400
    assert secret not in response.get_data(as_text=True)
    assert not (tmp_path / ".env").exists()


def test_persist_discord_replaces_existing_value(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "OTHER=value\nDISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/old\n",
        encoding="utf-8",
    )

    web_app._persist_discord_webhook_url(
        "https://discord.com/api/webhooks/new",
        env_path,
    )

    assert env_path.read_text(encoding="utf-8") == (
        "OTHER=value\nDISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/new\n"
    )


def test_default_launch_port_and_profile_are_showtimes_only(monkeypatch, tmp_path):
    captured = {}

    def fake_launch(port):
        captured["port"] = port
        return True, "ready"

    monkeypatch.setattr(web_app, "_launch_handoff_browser", fake_launch)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)

    response = app.test_client().post("/api/launch-handoff-browser", json={})

    assert response.status_code == 200
    assert captured["port"] == 9333
    assert "showtimes-chrome-debug-profile" in str(
        web_app._debug_user_data_dir("C:/Program Files/Google/Chrome/Application/chrome.exe")
    )


def test_launch_handoff_browser_detaches_chrome_from_console_on_posix(monkeypatch, tmp_path):
    captured = {}
    opened = {"value": False}

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        opened["value"] = True
        return object()

    monkeypatch.setattr(web_app, "_detect_chrome_executable", lambda: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    monkeypatch.setattr(web_app, "_debug_user_data_dir", lambda *_args, **_kwargs: tmp_path / "profile")
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: opened["value"])
    monkeypatch.setattr(web_app.subprocess, "Popen", fake_popen)

    ok, message = web_app._launch_handoff_browser(9333)

    assert ok is True
    assert "Browser launched" in message
    assert captured["kwargs"]["start_new_session"] is (web_app.os.name != "nt")
    assert captured["command"][0].endswith("Google Chrome")
    assert "--remote-debugging-port=9333" in captured["command"]


def test_non_object_start_payload_sends_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/payload"

    response = app.test_client().post("/api/start", json=[])

    assert response.status_code == 400
    assert [item["status"] for item in notifications] == ["搶票失敗"]
    assert app.bot_state["status"] == "error"


def test_runtime_setup_exception_sends_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    def fail_runtime_setup(_raw):
        raise RuntimeError("invalid runtime")

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "build_runtime_objects", fail_runtime_setup)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/runtime"

    response = app.test_client().post("/api/start", json={})

    assert response.status_code == 400
    assert [item["status"] for item in notifications] == ["搶票失敗"]
    assert app.bot_state["status"] == "error"


def test_missing_config_is_created_from_example_before_start(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: False)
    config_path = tmp_path / "config.yaml"
    app = web_app.create_app(str(config_path))
    app.config["TESTING"] = True

    assert config_path.exists()
    response = app.test_client().post("/api/start", json={})

    assert response.status_code == 400
    assert "Config not found" not in response.get_json()["error"]
    assert "9333" in response.get_json()["error"]


def test_closed_chrome_port_sends_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: False)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/port"

    response = app.test_client().post("/api/start", json={})

    assert response.status_code == 400
    assert [item["status"] for item in notifications] == ["搶票失敗"]
    assert app.bot_state["status"] == "error"


def test_showtime_read_exception_sends_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    async def fail_showtime_read(**_kwargs):
        raise RuntimeError("page unreadable")

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "read_showtime_options", fail_showtime_read)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/read"

    response = app.test_client().post("/api/start", json={})

    assert response.status_code == 502
    assert [item["status"] for item in notifications] == ["搶票失敗"]
    assert app.bot_state["status"] == "error"


def test_worker_start_exception_sends_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    class FailingThread:
        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/thread"
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app.threading, "Thread", FailingThread)

    response = app.test_client().post("/api/start", json={})

    assert response.status_code == 500
    assert [item["status"] for item in notifications] == ["搶票失敗"]
    assert app.bot_state["status"] == "error"
    assert app.bot_state["running"] is False


def test_late_discord_config_is_used_once_on_success(monkeypatch, tmp_path):
    started = threading.Event()
    finish = threading.Event()
    notifications = []

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            started.set()
            while not finish.is_set():
                await __import__("asyncio").sleep(0.01)
            return True

        async def close(self):
            pass

        def request_stop(self):
            finish.set()

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    client = app.test_client()

    start_response = client.post("/api/start", json={"event_name": "Late webhook"})
    assert start_response.status_code == 200
    assert started.wait(timeout=1)

    configure_response = client.post(
        "/api/notifications/discord",
        json={"webhook_url": "https://discord.com/api/webhooks/late"},
    )
    assert configure_response.status_code == 200
    finish.set()
    _wait_for_worker(app)

    assert len(notifications) == 2
    assert notifications[0]["status"] == "Discord monitoring is ready"
    assert notifications[1]["event_name"] == "Late webhook"
    assert notifications[1]["platform"] == "showtimes"
    assert notifications[1]["status"] == "搶票成功"
    status = client.get("/api/status").get_json()
    assert status["status"] == "success"
    assert status["discord_notification_sent"] is True
    assert status["discord_notification_status"] == "sent"
    assert any("Reached confirm order page" in item for item in status["logs"])


def test_worker_false_result_sends_one_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return False

        async def close(self):
            pass

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/failure"

    response = app.test_client().post("/api/start", json={})
    assert response.status_code == 200
    _wait_for_worker(app)

    assert [item["status"] for item in notifications] == ["搶票失敗"]
    status = app.test_client().get("/api/status").get_json()
    assert status["status"] == "error"
    assert status["discord_notification_sent"] is True
    assert status["discord_notification_status"] == "sent"
    assert any("before reaching confirm order page" in item for item in status["logs"])


def test_failure_notification_error_does_not_change_worker_error_state(monkeypatch, tmp_path):
    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return False

        async def close(self):
            pass

    async def fail_notification(**_kwargs):
        raise RuntimeError("delivery unavailable")

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fail_notification)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/failure-error"

    response = app.test_client().post("/api/start", json={})
    assert response.status_code == 200
    _wait_for_worker(app)

    status = app.test_client().get("/api/status").get_json()
    assert status["status"] == "error"
    assert status["discord_notification_sent"] is False
    assert status["discord_notification_status"] == "failed"


def test_worker_exception_sends_one_discord_failure_notification(monkeypatch, tmp_path):
    notifications = []

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            raise RuntimeError("worker exploded")

        async def close(self):
            pass

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/exception"

    response = app.test_client().post("/api/start", json={})
    assert response.status_code == 200
    _wait_for_worker(app)

    assert [item["status"] for item in notifications] == ["搶票失敗"]
    status = app.test_client().get("/api/status").get_json()
    assert status["status"] == "error"
    assert status["discord_notification_sent"] is True
    assert status["discord_notification_status"] == "sent"
    assert any("RuntimeError" in item for item in status["logs"])


def test_manual_stop_does_not_send_a_false_failure_notification(monkeypatch, tmp_path):
    started = threading.Event()
    stopped = threading.Event()
    notifications = []

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            started.set()
            while not stopped.is_set():
                await asyncio.sleep(0.01)
            return False

        async def close(self):
            pass

        def request_stop(self):
            stopped.set()

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/manual-stop"
    client = app.test_client()

    assert client.post("/api/start", json={}).status_code == 200
    assert started.wait(timeout=1)
    assert client.post("/api/stop").status_code == 200
    _wait_for_worker(app)

    assert notifications == []
    status = client.get("/api/status").get_json()
    assert status["status"] == "stopped"
    assert status["discord_notification_status"] == "not_sent"


def test_immediate_stop_prevents_worker_from_running_before_instance_publication(
    monkeypatch,
    tmp_path,
):
    constructor_started = threading.Event()
    release_constructor = threading.Event()
    run_called = threading.Event()
    notifications = []

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            constructor_started.set()
            assert release_constructor.wait(timeout=1)

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            run_called.set()
            return False

        async def close(self):
            pass

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/immediate-stop"
    client = app.test_client()

    assert client.post("/api/start", json={}).status_code == 200
    assert constructor_started.wait(timeout=1)
    assert client.post("/api/stop").status_code == 200
    release_constructor.set()
    _wait_for_worker(app)

    assert run_called.is_set() is False
    assert notifications == []
    status = client.get("/api/status").get_json()
    assert status["status"] == "stopped"
    assert status["discord_notification_status"] == "not_sent"


def test_late_stop_cannot_overwrite_a_terminal_success(monkeypatch, tmp_path):
    notification_started = threading.Event()
    release_notification = threading.Event()
    stop_result = {}

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return True

        async def close(self):
            pass

    async def blocked_send_discord(**_kwargs):
        notification_started.set()
        while not release_notification.is_set():
            await asyncio.sleep(0.01)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", blocked_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/late-stop"

    assert app.test_client().post("/api/start", json={}).status_code == 200
    assert notification_started.wait(timeout=1)

    def request_stop():
        with app.test_client() as client:
            stop_result["response"] = client.post("/api/stop")

    stop_thread = threading.Thread(target=request_stop)
    stop_thread.start()
    time.sleep(0.05)
    assert stop_thread.is_alive()

    release_notification.set()
    stop_thread.join(timeout=1)
    assert not stop_thread.is_alive()
    _wait_for_worker(app)

    assert stop_result["response"].status_code == 400
    status = app.test_client().get("/api/status").get_json()
    assert status["status"] == "success"
    assert status["discord_notification_status"] == "sent"


def test_discord_failure_does_not_change_success(monkeypatch, tmp_path):
    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return True

        async def close(self):
            pass

    async def failing_send_discord(**_kwargs):
        raise RuntimeError("private failure detail")

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", failing_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/private"

    response = app.test_client().post("/api/start", json={})
    assert response.status_code == 200
    _wait_for_worker(app)

    status = app.test_client().get("/api/status").get_json()
    assert status["status"] == "success"
    assert status["discord_notification_sent"] is False
    assert status["discord_notification_status"] == "failed"
    assert "private" not in str(status["logs"])


def test_worker_closes_flow_on_the_same_event_loop(monkeypatch, tmp_path):
    loop_ids = {}

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            loop_ids["run"] = id(asyncio.get_running_loop())
            return True

        async def close(self):
            loop_ids["close"] = id(asyncio.get_running_loop())

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)

    response = app.test_client().post("/api/start", json={})
    assert response.status_code == 200
    _wait_for_worker(app)

    assert loop_ids["run"] == loop_ids["close"]


def test_start_applies_timing_controls_to_the_flow(monkeypatch, tmp_path):
    captured = {}

    class FakeFlow:
        def __init__(self, cfg, _event, **_kwargs):
            captured.update(
                {
                    key: getattr(cfg.showtimes, key)
                    for key in web_app.SHOWTIMES_TIMING_DEFAULTS
                }
            )

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return True

        async def close(self):
            pass

    requested = {
        key: default + index + 0.25
        for index, (key, default) in enumerate(
            web_app.SHOWTIMES_TIMING_DEFAULTS.items()
        )
    }
    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)

    response = app.test_client().post("/api/start", json=requested)

    assert response.status_code == 200
    _wait_for_worker(app)
    assert captured == requested
    assert any("Timing seconds:" in item for item in app.bot_state["logs"])
    assert any("ticket-scan=" in item for item in app.bot_state["logs"])


def test_start_applies_new_seat_mode_and_normalized_anchor(monkeypatch, tmp_path):
    captured = {}

    class FakeFlow:
        def __init__(self, cfg, _event, **_kwargs):
            captured["mode"] = cfg.showtimes.seat_selection_mode
            captured["anchor"] = cfg.showtimes.seat_anchor
            captured["manual"] = cfg.showtimes.manual_seat_selection

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return True

        async def close(self):
            pass

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)

    response = app.test_client().post(
        "/api/start",
        json={"seat_selection_mode": "center_anchor", "seat_anchor": "4-8"},
    )

    assert response.status_code == 200
    _wait_for_worker(app)
    assert captured == {
        "mode": "center_anchor",
        "anchor": "4排8號",
        "manual": False,
    }
    assert any("Seat selection mode: center_anchor" in item for item in app.bot_state["logs"])
    assert any("Seat anchor: 4排8號" in item for item in app.bot_state["logs"])


def test_start_rejects_invalid_anchor_before_worker_starts(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)

    response = app.test_client().post(
        "/api/start",
        json={"seat_selection_mode": "center_anchor", "seat_anchor": "8"},
    )

    assert response.status_code == 400
    assert "seat_anchor" in response.get_json()["error"]
    assert app.bot_state["running"] is False


def test_anchor_fallback_sends_warning_without_suppressing_success(monkeypatch, tmp_path):
    notifications = []

    class FakeFlow:
        def __init__(self, *_args, **_kwargs):
            self.warning_callback = None

        def set_status_callback(self, _callback):
            pass

        def set_warning_callback(self, callback):
            self.warning_callback = callback

        def set_availability_callback(self, callback):
            self.availability_callback = callback

        async def run(self):
            assert self.warning_callback is not None
            self.warning_callback("指定座位 9排9號 不存在於目前影廳；已改用自動中央選位。")
            self.availability_callback("本次座位圖有 5 個可選座位。")
            await asyncio.sleep(0)
            return True

        async def close(self):
            pass

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/warning"
    app.bot_state["discord_mention_user_id"] = "123456789012345678"

    response = app.test_client().post("/api/start", json={})

    assert response.status_code == 200
    _wait_for_worker(app)
    statuses = [item["status"] for item in notifications]
    assert any(status.startswith("搶票警告：") for status in statuses)
    assert not any(status.startswith("發現空位") for status in statuses)
    results = [item for item in notifications if item["status"] == "搶票成功"]
    assert len(results) == 1
    assert "5 個可選座位" in results[0]["details"]
    assert "搶票成功" in statuses
    assert all(
        item["mention_user_id"] == "123456789012345678"
        for item in notifications
    )


def test_start_replaces_stale_client_target_when_page_has_one_showtime(monkeypatch, tmp_path):
    captured = {}

    class FakeFlow:
        def __init__(self, cfg, event, **_kwargs):
            captured["showtime_keyword"] = cfg.showtimes.showtime_keyword
            captured["option_id"] = event.presale_code

        def set_status_callback(self, _callback):
            pass

        async def run(self):
            return True

        async def close(self):
            pass

    async def current_showtimes(**_kwargs):
        return [{"optionId": "0", "text": "15:05", "value": "15:05"}]

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "read_showtime_options", current_showtimes)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)

    response = app.test_client().post(
        "/api/start",
        json={
            "selected_showtime_option_id": "9",
            "selected_showtime_value": "19:30",
        },
    )

    assert response.status_code == 200
    _wait_for_worker(app)
    assert captured == {"showtime_keyword": "15:05", "option_id": "0"}
    assert any(
        "Fresh page showtime: option 0 / 15:05" in item
        for item in app.bot_state["logs"]
    )


def test_start_rejects_stale_client_target_when_page_has_multiple_showtimes(monkeypatch, tmp_path):
    notifications = []

    async def current_showtimes(**_kwargs):
        return [
            {"optionId": "0", "text": "15:05", "value": "15:05"},
            {"optionId": "1", "text": "18:30", "value": "18:30"},
        ]

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "read_showtime_options", current_showtimes)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/preflight"

    response = app.test_client().post(
        "/api/start",
        json={
            "selected_showtime_option_id": "9",
            "selected_showtime_value": "19:30",
        },
    )

    assert response.status_code == 409
    assert "重新整理並重選場次" in response.get_json()["error"]
    assert app.bot_state["running"] is False
    assert [item["status"] for item in notifications] == ["搶票失敗"]
    assert app.bot_state["discord_notification_status"] == "sent"


def test_reset_clears_finished_run_and_refuses_while_running(tmp_path):
    app = _make_app(tmp_path)
    client = app.test_client()
    app.bot_state.update(status="success", mode="takeover", booking_details="x",
                         discord_notification_status="sent", discord_notification_sent=True)
    app.bot_state["logs"].append("done")

    app.bot_state["running"] = True
    assert client.post("/api/reset").status_code == 409
    assert app.bot_state["status"] == "success"

    app.bot_state["running"] = False
    response = client.post("/api/reset", json={"return_to_showtimes": True})
    assert response.status_code == 200
    assert response.get_json()["status"] == "reset"
    status = client.get("/api/status").get_json()
    assert (status["status"], status["mode"], status["logs"]) == ("idle", "idle", [])
    assert status["discord_notification_sent"] is False


EVENT_URL = "https://www.showtimes.com.tw/ticketing/selectEvents/12345/67"


def test_saved_showtimes_round_trip(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    client = app.test_client()
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "_current_event_page",
                        lambda _port, _filter: {"url": EVENT_URL, "title": "測試電影"})
    assert client.get("/api/cases").get_json() == {"cases": []}

    response = client.post("/api/cases", json={
        "name": "19:00 · 1 張全票", "debug_port": 9333,
        "showtime": {"option_id": "4862271", "value": "19:00", "text": "12/20 19:00"},
        "settings": {"ticket_count": "1", "ticket_type": "full", "debug_port": 9999, "nested": {"x": 1}},
        "timing": {"seat_stale_refresh_seconds": 0.5},
    })
    assert response.status_code == 201
    case = response.get_json()["case"]
    assert case["page_url"] == EVENT_URL and case["name"] == "測試電影 · 19:00 · 1 張全票"
    assert case["showtime"] == {"option_id": "4862271", "value": "19:00", "text": "12/20 19:00"}
    assert case["settings"] == {"ticket_count": "1", "ticket_type": "full"}
    assert case["timing"] == {"seat_stale_refresh_seconds": 0.5}
    assert [item["id"] for item in client.get("/api/cases").get_json()["cases"]] == [case["id"]]

    assert client.delete(f"/api/cases/{case['id']}").status_code == 200
    assert client.delete(f"/api/cases/{case['id']}").status_code == 404
    assert client.get("/api/cases").get_json() == {"cases": []}


def test_saved_showtime_needs_an_event_page(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "_current_event_page", lambda _port, _filter: {"url": "", "title": ""})
    response = app.test_client().post("/api/cases", json={"showtime": {"value": "19:00"}})
    assert response.status_code == 400
    assert app.test_client().get("/api/cases").get_json() == {"cases": []}


@pytest.mark.parametrize("url", [
    "https://evil.example/ticketing/selectEvents/1/2",
    "http://www.showtimes.com.tw/ticketing/selectEvents/1/2",
    "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
    "",
])
def test_navigate_only_accepts_showtimes_event_pages(tmp_path, monkeypatch, url):
    app = _make_app(tmp_path)

    async def forbidden(*_args):
        pytest.fail("must not navigate")
    monkeypatch.setattr(web_app, "_navigate_target", forbidden)
    assert app.test_client().post("/api/navigate", json={"url": url}).status_code == 400


def test_navigate_sends_chrome_to_the_saved_page(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    calls = []

    async def navigate(cdp_url, page_filter, url):
        calls.append((cdp_url, page_filter, url))
    monkeypatch.setattr(web_app, "_navigate_target", navigate)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    response = app.test_client().post("/api/navigate", json={"url": EVENT_URL, "debug_port": 9333})
    assert response.status_code == 200
    assert calls == [("http://127.0.0.1:9333", "showtimes.com.tw/ticketing", EVENT_URL)]

    app.bot_state["running"] = True
    assert app.test_client().post("/api/navigate", json={"url": EVENT_URL}).status_code == 409
    app.bot_state["running"] = False


def test_saved_showtime_name_is_movie_venue_time_tickets(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    url = "https://www.showtimes.com.tw/ticketing/selectEvents/2/13227?date=2026-12-12"
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "_current_event_page", lambda _port, _filter: {"url": url, "title": ""})
    monkeypatch.setattr(web_app, "_event_page_info",
                        lambda *_args: {"movie": "樂園追放 1+2連映場", "venue": "台北欣欣秀泰影城"})
    case = app.test_client().post("/api/cases", json={
        "tickets": "2 張全票", "showtime": {"option_id": "0", "value": "18:00", "text": "18:00"},
    }).get_json()["case"]
    assert case["name"] == "樂園追放 1+2連映場 · 台北欣欣 · 12/12 18:00 · 2 張全票"
    assert case["movie_title"] == "樂園追放 1+2連映場" and case["venue"] == "台北欣欣秀泰影城"

    # 讀不到電影與影城時，名稱仍有時間與張數
    monkeypatch.setattr(web_app, "_event_page_info", lambda *_args: {"movie": "", "venue": ""})
    case = app.test_client().post("/api/cases", json={
        "tickets": "1 張全票", "showtime": {"option_id": "0", "value": "18:00", "text": "18:00"},
    }).get_json()["case"]
    assert case["name"] == "12/12 18:00 · 1 張全票"


def test_showtimes_jobs_can_be_renamed_and_names_survive_restart(tmp_path):
    app = _make_app(tmp_path)
    manager = app.job_manager
    job = app.test_client().post("/api/jobs", json={"name": "二號"}).get_json()["job"]
    assert manager.rename(job["id"], " 欣欣 18:00 ")["name"] == "欣欣 18:00"
    assert manager.rename("default", "主力")["name"] == "主力"
    with pytest.raises(ValueError):
        manager.rename("default", "  ")
    with pytest.raises(KeyError):
        manager.rename("nope", "x")

    restarted = _make_app(tmp_path)
    assert {item["id"]: item["name"] for item in restarted.job_manager.list_jobs()} == {
        "default": "主力", job["id"]: "欣欣 18:00"}


def test_discord_notification_uses_saved_case_cinema(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    notifications = []

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "saved_showtimes.json").write_text(json.dumps([
        {"id": "a", "page_url": "https://www.showtimes.com.tw/ticketing/selectEvents/2/13227?date=2026-12-12",
         "venue": "板橋大遠百秀泰影城"},
        {"id": "b", "page_url": "https://www.showtimes.com.tw/ticketing/selectEvents/5/13227", "venue": "台中站前秀泰影城"},
    ], ensure_ascii=False), encoding="utf-8")
    app = _make_app(tmp_path)
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/payload"
    app.bot_instance = SimpleNamespace(
        _target_event_url="https://www.showtimes.com.tw/ticketing/selectEvents/2/13227?date=2026-12-13")

    assert app.test_client().post("/api/start", json=[]).status_code == 400

    assert notifications[0]["cinema"] == "板橋大遠百秀泰影城"
    assert notifications[0]["job_name"]
    assert "任務：" not in notifications[0]["details"]


def test_macos_console_bind_skips_slow_loopback_reverse_dns(monkeypatch):
    calls = []

    def slow_getfqdn(name=""):
        calls.append(name)
        raise AssertionError("loopback bind must not reverse-resolve")

    monkeypatch.setattr(web_app.sys, "platform", "darwin")
    monkeypatch.setattr(web_app.socket, "getfqdn", slow_getfqdn)
    web_app._avoid_macos_mdns_bind_stall()

    assert web_app.socket.getfqdn("127.0.0.1") == "127.0.0.1"
    assert web_app.socket.getfqdn("localhost") == "localhost"
    assert web_app.socket.getfqdn("::1") == "::1"
    assert calls == []


def test_macos_console_bind_keeps_reverse_dns_for_other_hosts(monkeypatch):
    monkeypatch.setattr(web_app.sys, "platform", "darwin")
    monkeypatch.setattr(web_app.socket, "getfqdn", lambda name="": f"resolved:{name}")
    web_app._avoid_macos_mdns_bind_stall()

    assert web_app.socket.getfqdn("example.test") == "resolved:example.test"
