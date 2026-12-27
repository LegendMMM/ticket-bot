"""One owner for a VieShow run, its thread, loop, state, and cleanup."""
from __future__ import annotations

import asyncio
from collections import deque
import threading
import time
from uuid import uuid4

from ticket_bot.notifications import hub
from ticket_bot.platforms.vieshow_parser import THEATER_CODES
from ticket_bot.web.notifications import redact
from ticket_bot.web.runtime import RuntimeSpec


LOG_REPEAT_WINDOW = 3


def _can_deliver(notifications) -> bool:
    """有 Webhook，或 Discord 遙控 Bot 在線。"""
    can = getattr(notifications, "can_deliver", None)
    return bool(can) if can is not None else bool(getattr(notifications, "webhook", ""))


class RunConflict(RuntimeError):
    pass


def create_bot(spec: RuntimeSpec):
    if spec.mode == "takeover":
        from ticket_bot.vieshow_takeover_v3 import VieShowTakeoverV3
        bot = VieShowTakeoverV3(spec.config, spec.event, session=spec.session)
        timing = getattr(spec, "timing", None)
        if timing is not None:
            bot.timing = timing  # read at run time, so swapping after init is safe
        return bot
    from ticket_bot.platforms.vieshow import VieShowBot
    return VieShowBot(spec.config, spec.event, session=spec.session)


class RunController:
    def __init__(self, notifications, *, bot_factory=create_bot, thread_factory=None):
        self.notifications = notifications
        self.bot_factory = bot_factory
        self.thread_factory = thread_factory or threading.Thread
        self.lock = threading.RLock()
        self.thread = None
        self.bot = None
        self.loop = None
        self.task = None
        self.stop_event = threading.Event()
        self.secrets = ()
        self._log_tail: list[list] = []
        self.state = {
            "running": False, "mode": "", "status": "idle", "phase": "idle",
            "run_id": "", "logs": deque(maxlen=300), "revision": 0,
            "started_at": None, "finished_at": None,
            "discord_notification_sent": False, "notification_status": "idle",
            "blocked_reason": "", "showtime_url": "",
        }

    def add_log(self, message: str) -> None:
        with self.lock:
            safe = redact(message, (*self.secrets, self.notifications.webhook))
            stamp = time.strftime('%H:%M:%S')
            logs = self.state["logs"]
            # Retry loops alternate a few identical lines every second; fold
            # them into one counted line so 300 entries keep real history.
            tail = self._log_tail
            # Only trust the tail if it still mirrors the newest log entries.
            if len(tail) > len(logs) or any(
                logs[-back] != entry[2] for back, entry in enumerate(reversed(tail), start=1)
            ):
                tail = []
            is_state = message.startswith("State: ")
            match = None
            for back, entry in enumerate(reversed(tail), start=1):
                # Ordinary lines never fold across a page change: that would
                # move their timestamp past the "State:" line after them.
                # State lines themselves may still fold (page flapping).
                if back > 1 and not is_state and tail[-back + 1][0].startswith("State: "):
                    break
                if entry[0] == safe:
                    match = (back, entry)
                    break
            if match is not None:
                back, entry = match
                entry[1] += 1
                entry[2] = f"[{stamp}] {safe}（重複 ×{entry[1]}）"
                logs[-back] = entry[2]
            else:
                line = f"[{stamp}] {safe}"
                logs.append(line)
                tail.append([safe, 1, line])
                del tail[:-LOG_REPEAT_WINDOW]
            self._log_tail = tail
            if message.startswith("State: "):
                self.state["phase"] = message.removeprefix("State: ").strip()
            self.state["revision"] += 1

    def snapshot(self) -> dict:
        with self.lock:
            return {**self.state, "logs": list(self.state["logs"]),
                    "discord_configured": bool(self.notifications.webhook),
                    "discord_enabled": getattr(self.notifications, "enabled", True),
                    "discord_mention_configured": bool(getattr(self.notifications, "mention_user_id", ""))}

    def start(self, spec: RuntimeSpec, webhook: str = "") -> str:
        with self.lock:
            if self.state["running"]:
                raise RunConflict("Bot is already running")
            if webhook:
                self.notifications.use_webhook(webhook)
            self.stop_event = threading.Event()
            self.secrets = (spec.config.vieshow.ishow_email, spec.config.vieshow.ishow_password)
            run_id = uuid4().hex
            self.state.update(running=True, mode=spec.mode, status="running", phase="starting",
                              run_id=run_id, started_at=time.time(), finished_at=None,
                              discord_notification_sent=False, notification_status="idle",
                              blocked_reason="")
            self.state["logs"].clear()
            self._log_tail = []
            self.add_log(f"Starting mode: {spec.mode}")
            self.add_log(f"Showtime: {spec.event.date_keyword or '(not set)'}")
            self.add_log(f"Sale time: {spec.event.sale_time or '(not set)'}")
            self.add_log(f"Tickets: {spec.event.ticket_count}, type: {spec.config.vieshow.ticket_type}")
            try:
                self.thread = self.thread_factory(target=lambda: self._worker(spec), daemon=True)
                self.thread.start()
            except Exception as exc:
                self.state.update(running=False, status="error", phase="error", finished_at=time.time())
                self.add_log(f"Worker could not start: {exc}")
                self.secrets = ()
                raise
            return run_id

    def reset(self) -> None:
        """Clear a finished run so the task can be used for the next showtime."""
        with self.lock:
            if self.state["running"]:
                raise RunConflict("Bot is already running")
            self.state.update(mode="", status="idle", phase="idle", run_id="", started_at=None,
                              finished_at=None, discord_notification_sent=False,
                              notification_status="idle", blocked_reason="")
            self.state["logs"].clear()
            self._log_tail = []
            self.state["revision"] += 1

    def stop(self) -> bool:
        with self.lock:
            if not self.state["running"] or self.state["status"] in {"success", "error", "stopped"}:
                return False
            if self.stop_event.is_set():
                return True
            self.stop_event.set()
            self.state["status"] = "stopping"
            self.add_log("Stop requested")
            loop = self.loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(self._interrupt)
            return True

    def _interrupt(self) -> None:
        if self.bot is not None:
            try:
                self.bot.request_stop()
            except Exception as exc:
                self.add_log(f"Stop callback: {exc}")
        if self.task is not None and not self.task.done():
            self.task.cancel()

    def _cinema(self, spec: RuntimeSpec) -> dict:
        """通知要帶的影城：BOT 點場次時讀到的分館，沒有就用設定的影城代碼／關鍵字。"""
        picked = getattr(self.bot, "_picked_showtime", None)
        cinema = str(picked.get("cinema") or "").strip() if isinstance(picked, dict) else ""
        vieshow = getattr(spec.config, "vieshow", None)
        if not cinema and vieshow is not None:
            code = str(getattr(vieshow, "theater_code", "") or "").strip().upper()
            cinema = THEATER_CODES.get(code) or str(getattr(vieshow, "theater_keyword", "") or "").strip()
        return {"cinema": cinema} if cinema else {}

    async def _send_attention(self, spec: RuntimeSpec, status: str, details: str = "") -> bool:
        notify = getattr(self.notifications, "notify_attention", None)
        if notify is None or not getattr(self.notifications, "enabled", True) or not _can_deliver(self.notifications):
            self.add_log(f"Discord 通知未開啟，沒有送出提醒：{status}")
            return False
        try:
            sent = bool(await notify(spec.event, status=status, details=details, **self._cinema(spec)))
        except Exception as exc:
            self.add_log(f"Discord 提醒送出失敗：{exc}")
            return False
        self.add_log(f"已傳 Discord 提醒：{status}" if sent else f"Discord 拒絕這則提醒：{status}")
        return sent

    async def _execute(self, spec: RuntimeSpec) -> None:
        # 這次流程送出的提醒都屬於這個任務（Discord 遙控 Bot 用來接到正確的狀態卡）。
        hub.current_job.set(str(getattr(self, "job_ref", "") or ""))
        self.bot = self.bot_factory(spec)
        self.bot.set_status_callback(self.add_log)
        set_alert = getattr(self.bot, "set_alert_callback", None)
        if callable(set_alert):
            set_alert(lambda status, details="": self._send_attention(spec, status, details))
        set_ticket_page = getattr(self.bot, "set_ticket_page_callback", None)
        on_ticket_page = getattr(spec, "on_ticket_page", None)
        if callable(set_ticket_page) and callable(on_ticket_page):
            set_ticket_page(on_ticket_page)
        if self.stop_event.is_set():
            return
        success = await (self.bot.watch(interval=spec.watch_interval) if spec.mode == "watch" else self.bot.run())
        with self.lock:
            if self.stop_event.is_set():
                return
            self.state["status"] = "success" if success else "error"
            self.add_log("Finished successfully" if success else "Finished without success")
        blocked_reason = str(getattr(self.bot, "blocked_reason", "") or "")
        with self.lock:
            self.state["blocked_reason"] = blocked_reason
        if not success and blocked_reason:
            notify_blocked = getattr(self.notifications, "notify_blocked", None)
            if notify_blocked is not None and getattr(self.notifications, "enabled", True) and _can_deliver(self.notifications):
                try:
                    sent = await notify_blocked(spec.event, reason=blocked_reason, **self._cinema(spec))
                    self.add_log("Discord block alert sent." if sent else "Discord block alert was rejected.")
                except Exception as exc:
                    self.add_log(f"Discord block alert failed: {exc}")
            return
        if success and not getattr(self.notifications, "enabled", True):
            with self.lock:
                self.state["notification_status"] = "disabled"
        elif success and _can_deliver(self.notifications):
            with self.lock:
                self.state["notification_status"] = "sending"
            try:
                details = getattr(self.bot, "notification_details", "")
                sent = await self.notifications.notify_success(spec.event, **({"details": details} if details else {}),
                                                               **self._cinema(spec))
                with self.lock:
                    self.state["discord_notification_sent"] = sent
                    self.state["notification_status"] = "sent" if sent else "failed"
                self.add_log("Discord seat notification sent." if sent else "Discord seat notification was rejected.")
            except Exception as exc:
                with self.lock:
                    self.state["notification_status"] = "failed"
                self.add_log(f"Discord seat notification failed: {exc}")

    def _worker(self, spec: RuntimeSpec) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            with self.lock:
                self.loop = loop
                if self.stop_event.is_set():
                    return
                self.task = loop.create_task(self._execute(spec))
            loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            self.add_log("Run stopped; closing browser connection.")
        except Exception as exc:
            with self.lock:
                if not self.stop_event.is_set():
                    self.state["status"] = "error"
            self.add_log(f"[error] {type(exc).__name__}: {exc}")
        finally:
            # CDP resources are closed on the same loop that created them.
            # Keep running=True until all cleanup finishes so restart cannot race it.
            with self.lock:
                self.state["phase"] = "cleanup"
            if self.bot is not None:
                try:
                    loop.run_until_complete(asyncio.wait_for(self.bot.close(), timeout=10))
                except Exception as exc:
                    self.add_log(f"Cleanup failed: {exc}")
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
            asyncio.set_event_loop(None)
            with self.lock:
                if self.stop_event.is_set():
                    self.state["status"] = "stopped"
                self.state.update(running=False, phase=self.state["status"], finished_at=time.time())
                # Remember the movie's showtime page so a reset can return there.
                showtime_url = getattr(self.bot, "_showtime_url", "") if self.bot is not None else ""
                if isinstance(showtime_url, str) and showtime_url:
                    self.state["showtime_url"] = showtime_url
                self.state["revision"] += 1
                self.bot = self.loop = self.task = None
                self.secrets = ()
