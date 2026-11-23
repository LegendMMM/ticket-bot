"""Lifecycle regressions across the HTTP/worker boundary, without real bookings."""
from __future__ import annotations

import asyncio
import threading

import pytest

from ticket_bot.web.controller import RunConflict, RunController
from ticket_bot.web.notifications import NotificationService
from ticket_bot.web.runtime import build_runtime_objects


class DeferredThread:
    def __init__(self, target, daemon):
        self.target = target

    def start(self):
        pass


@pytest.fixture
def notifications(tmp_path):
    async def send(**kwargs):
        return True
    return NotificationService(tmp_path / ".env", "", send, lambda *args: None)


def spec():
    return build_runtime_objects({"mode": "takeover", "ticket_count": 1})


def test_two_simultaneous_starts_create_only_one_worker(notifications):
    controller = RunController(notifications, thread_factory=DeferredThread)
    barrier = threading.Barrier(3)
    results = []

    def start():
        barrier.wait()
        try:
            results.append(controller.start(spec()))
        except RunConflict:
            results.append("conflict")

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert results.count("conflict") == 1
    assert controller.snapshot()["running"] is True


def test_stop_before_worker_starts_never_creates_bot(notifications):
    created = []
    controller = RunController(notifications, bot_factory=lambda spec: created.append(spec), thread_factory=DeferredThread)
    controller.start(spec())
    assert controller.stop()
    assert controller.snapshot()["status"] == "stopping"
    controller.thread.target()
    assert not created
    assert controller.snapshot()["status"] == "stopped"
    assert controller.snapshot()["running"] is False


def test_cleanup_same_loop_blocks_restart_and_preserves_terminal_result(notifications):
    observed = {}

    class Bot:
        def set_status_callback(self, callback):
            pass

        async def run(self):
            observed["run_loop"] = asyncio.get_running_loop()
            return True

        async def close(self):
            observed["close_loop"] = asyncio.get_running_loop()
            assert controller.snapshot()["running"] is True
            assert controller.stop() is False
            with pytest.raises(RunConflict):
                controller.start(spec())

    controller = RunController(notifications, bot_factory=lambda spec: Bot(), thread_factory=DeferredThread)
    controller.start(spec())
    controller.thread.target()
    assert observed["run_loop"] is observed["close_loop"]
    assert observed["run_loop"].is_closed()
    assert controller.snapshot()["status"] == "success"
    assert controller.snapshot()["running"] is False


def test_stop_cancels_blocked_run_and_finishes_cleanup(notifications):
    entered, closed = threading.Event(), threading.Event()

    class Bot:
        def set_status_callback(self, callback):
            pass

        def request_stop(self):
            pass

        async def run(self):
            entered.set()
            await asyncio.Event().wait()

        async def close(self):
            closed.set()

    controller = RunController(notifications, bot_factory=lambda spec: Bot())
    controller.start(spec())
    assert entered.wait(3)
    assert controller.stop()
    controller.thread.join(timeout=3)
    assert not controller.thread.is_alive()
    assert closed.is_set()
    assert controller.snapshot()["status"] == "stopped"


def test_thread_start_failure_can_retry(notifications):
    class BrokenThread(DeferredThread):
        def start(self):
            raise RuntimeError("thread unavailable")

    controller = RunController(notifications, thread_factory=BrokenThread)
    with pytest.raises(RuntimeError):
        controller.start(spec())
    assert controller.snapshot()["running"] is False
    controller.thread_factory = DeferredThread
    assert controller.start(spec())


def test_notification_failure_keeps_booking_success_and_redacts_secrets(notifications):
    secret = "https://discord.com/api/webhooks/test-secret"

    async def failed_sender(**kwargs):
        raise RuntimeError(f"Request failed: {secret}")

    notifications.sender = failed_sender
    notifications.use_webhook(secret)

    class Bot:
        def set_status_callback(self, callback):
            self.log = callback

        async def run(self):
            self.log("State: order_confirm")
            return True

        async def close(self):
            pass

    controller = RunController(notifications, bot_factory=lambda spec: Bot(), thread_factory=DeferredThread)
    controller.start(spec())
    controller.thread.target()
    snapshot = controller.snapshot()
    assert snapshot["status"] == "success"
    assert snapshot["notification_status"] == "failed"
    assert secret not in str(snapshot)


def test_notifications_updated_while_waiting_are_used_at_completion(notifications):
    calls = []

    async def sender(**kwargs):
        calls.append(kwargs["webhook_url"])
        return True

    notifications.sender = sender
    notifications.use_webhook("https://discord.com/api/webhooks/old")

    class Bot:
        def set_status_callback(self, callback):
            pass

        async def run(self):
            notifications.use_webhook("https://discord.com/api/webhooks/new")
            return True

        async def close(self):
            pass

    controller = RunController(notifications, bot_factory=lambda spec: Bot(), thread_factory=DeferredThread)
    controller.start(spec())
    controller.thread.target()
    assert calls == ["https://discord.com/api/webhooks/new"]
    assert controller.snapshot()["discord_notification_sent"] is True


def test_blocked_run_sends_block_alert_not_success(notifications):
    calls = []

    async def sender(**kwargs):
        calls.append(kwargs)
        return True

    notifications.sender = sender
    notifications.use_webhook("https://discord.com/api/webhooks/1/abc")

    class Bot:
        blocked_reason = "Akamai Access Denied (403)"

        def set_status_callback(self, callback):
            self.log = callback

        async def run(self):
            return False

        async def close(self):
            pass

    controller = RunController(notifications, bot_factory=lambda spec: Bot(), thread_factory=DeferredThread)
    controller.start(spec())
    controller.thread.target()
    snapshot = controller.snapshot()
    assert snapshot["status"] == "error"
    assert snapshot["discord_notification_sent"] is False
    assert len(calls) == 1
    assert calls[0]["status"] == "被威秀阻擋，已停止"
    assert "Akamai" in calls[0]["details"]


def test_repeated_retry_logs_fold_into_counted_lines(notifications):
    controller = RunController(notifications, thread_factory=DeferredThread)
    controller.add_log("State: ticket_showtime")
    for _ in range(50):
        controller.add_log("場次 15:50 目前只顯示售完／未開放提示，重新整理等待釋票。")
        controller.add_log("場次尚未開放，重整頁面後重試。")
    controller.add_log("State: ticket_type")
    logs = controller.snapshot()["logs"]
    assert len(logs) == 4
    assert logs[1].endswith("（重複 ×50）") and "售完" in logs[1]
    assert logs[2].endswith("（重複 ×50）") and "尚未開放" in logs[2]
    assert controller.snapshot()["phase"] == "ticket_type"


def test_log_folding_never_overwrites_foreign_entries(notifications):
    controller = RunController(notifications, thread_factory=DeferredThread)
    controller.add_log("retry")
    controller.state["logs"].append("external line")
    controller.add_log("retry")
    assert controller.snapshot()["logs"][1] == "external line"
    assert len(controller.snapshot()["logs"]) == 3


def test_blocked_reason_is_exposed_and_reset_on_start(notifications):
    class BlockedBot:
        blocked_reason = "Akamai Access Denied (403)"

        def set_status_callback(self, callback):
            pass

        async def run(self):
            return False

    controller = RunController(notifications, bot_factory=lambda spec: BlockedBot(), thread_factory=DeferredThread)
    asyncio.run(controller._execute(spec()))
    assert controller.snapshot()["blocked_reason"] == "Akamai Access Denied (403)"
    controller.start(spec())
    assert controller.snapshot()["blocked_reason"] == ""


def test_log_folding_does_not_cross_a_page_change(notifications):
    controller = RunController(notifications, thread_factory=DeferredThread)
    controller.add_log("Clicked primary continue button.")
    controller.add_log("State: seat_selection")
    controller.add_log("Clicked primary continue button.")
    logs = controller.snapshot()["logs"]
    assert [line.split("] ", 1)[1] for line in logs] == [
        "Clicked primary continue button.", "State: seat_selection", "Clicked primary continue button."]


def test_flapping_page_states_still_fold(notifications):
    controller = RunController(notifications, thread_factory=DeferredThread)
    for _ in range(20):
        controller.add_log("State: unknown")
        controller.add_log("State: seat_selection")
    logs = controller.snapshot()["logs"]
    assert len(logs) == 2 and all(line.endswith("（重複 ×20）") for line in logs)
    assert controller.snapshot()["phase"] == "seat_selection"


def test_reset_clears_a_finished_run_but_keeps_the_showtime_page(notifications):
    controller = RunController(notifications, thread_factory=DeferredThread)
    controller.add_log("State: order_confirm")
    controller.state.update(status="success", phase="success", run_id="abc", blocked_reason="x",
                            showtime_url="https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?movie=1")
    controller.reset()
    snap = controller.snapshot()
    assert (snap["status"], snap["phase"], snap["run_id"], snap["blocked_reason"], snap["logs"]) == ("idle", "idle", "", "", [])
    assert snap["showtime_url"].endswith("movie=1")
    controller.state["running"] = True
    with pytest.raises(RunConflict):
        controller.reset()


def test_worker_remembers_the_movie_showtime_page(notifications):
    class Bot:
        _showtime_url = "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=12|QS&movie=HO1"

        def set_status_callback(self, callback):
            pass

        async def run(self):
            return False

        async def close(self):
            pass

    controller = RunController(notifications, bot_factory=lambda spec: Bot(), thread_factory=DeferredThread)
    controller.start(spec())
    controller._worker(spec())
    assert controller.snapshot()["showtime_url"].endswith("movie=HO1")


def _service_with_webhook(tmp_path):
    async def send(**kwargs):
        return True
    return NotificationService(tmp_path / ".env", "https://discord.com/api/webhooks/x", send, lambda *args: None)


def test_attention_alert_goes_to_discord_when_enabled(tmp_path):
    sent = []

    async def notify_attention(event, status, details=""):
        sent.append((status, details))
        return True

    notifications = _service_with_webhook(tmp_path)
    notifications.notify_attention = notify_attention
    controller = RunController(notifications, thread_factory=DeferredThread)
    assert asyncio.run(controller._send_attention(spec(), "選位被威秀擋下，需要手動處理", "C排 28號")) is True
    assert sent == [("選位被威秀擋下，需要手動處理", "C排 28號")]
    assert any("已傳 Discord 提醒" in line for line in controller.snapshot()["logs"])


def test_attention_alert_is_only_logged_when_discord_is_off(tmp_path):
    async def notify_attention(event, status, details=""):
        raise AssertionError("must not send while notifications are off")

    notifications = _service_with_webhook(tmp_path)
    notifications.save_preferences({"enabled": False, "mention_user_id": ""})
    notifications.notify_attention = notify_attention
    controller = RunController(notifications, thread_factory=DeferredThread)
    assert asyncio.run(controller._send_attention(spec(), "選位被威秀擋下", "")) is False
    assert any("Discord 通知未開啟" in line for line in controller.snapshot()["logs"])


def test_notify_attention_sends_status_and_details(tmp_path):
    calls = []

    async def sender(**kwargs):
        calls.append(kwargs)
        return True

    service = NotificationService(tmp_path / ".env", "https://discord.com/api/webhooks/x", sender, lambda *a: None)
    assert asyncio.run(service.notify_attention(spec().event, status="選位被威秀擋下", details="C排 28號")) is True
    assert calls[0]["status"] == "選位被威秀擋下" and "C排 28號" in calls[0]["details"]
