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
    (tmp_path / ".env").write_text(f"DISCORD_WEBHOOK_URL={secret}\n", encoding="utf-8")
    app = _make_app(tmp_path)

    payload = app.test_client().get("/api/status").get_json()

    assert payload["discord_configured"] is True
    assert payload["discord_test_status"] == "not_tested"
    assert secret not in str(payload)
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
    assert "抵達確認訂單頁就立即停止並通知" in body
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
