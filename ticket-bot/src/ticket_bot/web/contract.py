"""威秀 BOT 對派遣板的合約轉接（合約見 ticket_bot.contract）。

威秀自己的東西都在這個資料夾：流程在 vieshow_takeover_v3，控制台 API 在 web.app。
這個檔只做翻譯：把合約的動作轉成威秀原本的 API，把威秀的階段翻成給人看的字。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from ticket_bot.contract import BotError, call, job_snapshot, status_snapshot
from ticket_bot.platforms.vieshow_parser import THEATER_CODES
from ticket_bot.vieshow_takeover_v3.timing import KNOBS as TIMING_KNOBS
from ticket_bot.web.app import create_app

TICKET_TYPES = {"full": "全票", "student": "學生票", "ishow": "iShow 會員票", "senior": "敬老票", "love": "愛心票"}
STEPS = ["等開賣", "場次", "訂票規定", "票種", "選位", "付款頁"]
STEP_OF = {"ticket_showtime": 1, "site_error": 1, "booking_option": 2, "booking_rules": 2, "ticket_type": 3,
           "seat_selection": 4, "order_confirm": 5, "success": 5}
PHASES = {
    "idle": "等待開始", "starting": "正在連接 Chrome", "ticket_showtime": "等開賣／重整場次",
    "booking_option": "選擇購票方式", "booking_rules": "同意訂票規定", "ticket_type": "選票種與張數",
    "seat_selection": "選位／等待釋票", "login_required": "等待登入 iShow", "order_confirm": "已到付款頁",
    "site_error": "威秀網站出錯，稍後自動重試", "blocked": "被威秀擋下", "unknown": "判斷頁面中",
    "cleanup": "正在收尾", "success": "完成", "error": "已結束", "stopped": "已停止",
}
TEXTS = {
    "done": "已到付款頁",
    "done_action": "到 Chrome 付款",
    "running_hint": "",
    "success_hint": "座位已保留，請到 Chrome 登入並付款",
    "alert_title": "已保留座位！",
    "alert_text": "請馬上到 Chrome 登入並付款，座位只保留約 10 分鐘。不要重新開始這個任務，會把頁面跳走。",
    "blocked": "被威秀擋下",
    "restart_warning": "這個任務已經保留座位、正在等你付款。\n重新開始會讓 Chrome 跳離付款頁，座位可能會被放掉。",
    "reset_label": "重置",
    "reset_title": "清掉這次的結果與紀錄，Chrome 回到這部片的場次頁，準備搶下一場",
    "reset_confirm": "座位還保留在 Chrome 的付款頁。\n重置會讓 Chrome 回到場次頁，沒付款的座位會被放掉。\n\n已經付完款、或不要這張了才按「重置」。",
    "reset_confirm_title": "確定要重置？",
    "reset_confirm_ok": "重置",
    "reset_danger": "1",
    "delete_note": "只會從清單移除，Chrome 的登入資料會保留。",
    "chrome_open_hint": "在 Chrome 登入威秀、打開要搶的場次頁，再按「抓場次」。",
    "chrome_closed_hint": "按「開啟 Chrome」，在新視窗登入威秀並打開要搶的場次頁。",
}


def _in_future(sale_at: str) -> bool:
    try:
        return datetime.strptime(sale_at, "%Y-%m-%d %H:%M") > datetime.now()
    except ValueError:
        return False


def _step(status: str, running: bool, phase: str, sale_at: str) -> int:
    if status == "success":
        return 5
    if not running and status != "stopping":
        return -1
    if phase == "starting" or (phase == "ticket_showtime" and _in_future(sale_at)):
        return 0
    return STEP_OF.get(phase, -1)


class VieShowBot:
    key = "v"
    label = "威秀"
    legacy_port = 5000

    def __init__(self, config_path: str | Path = "config.yaml"):
        self.app = create_app(str(config_path))    # 威秀自己偵測 Chrome 開了沒，不需要派遣板代勞
        self.registry = self.app.extensions["vieshow_jobs"]
        self.notifications = self.app.extensions["vieshow_notifications"]
        self.mounts = {"/v": self.app}

    def describe(self) -> dict:
        knobs = [{name: getattr(knob, name) for name in ("key", "label", "default", "minimum", "maximum", "hint")}
                 for knob in TIMING_KNOBS]
        return {"key": self.key, "label": self.label, "panel": "custom", "panel_script": "/v/static/dispatch_panel.js",
                "legacy_port": self.legacy_port,
                "steps": STEPS, "capabilities": ["quick_start", "rename", "delete", "reset"], "texts": TEXTS,
                "panel_data": {"theaters": THEATER_CODES, "timing_knobs": knobs}}

    def _job(self, job_id: str):
        try:
            return self.registry.get(str(job_id))
        except ValueError as exc:
            raise BotError(str(exc), 404) from exc

    def _path(self, path: str, job_id: str) -> str:
        self._job(job_id)
        return f"{path}?job={quote(str(job_id), safe='')}"

    def jobs(self) -> list[dict]:
        items = []
        for job in self.registry.snapshots():
            wanted = job.get("summary") or {}
            count = wanted.get("ticket_count")
            summary = " · ".join(part for part in (
                wanted.get("showtime") or "目前頁面",
                f"{count} 張{TICKET_TYPES.get(wanted.get('ticket_type'), '')}" if count else "") if part)
            sale_at = str(wanted.get("sale_at") or "")
            items.append(job_snapshot(
                id=job["id"], name=job["name"], debug_port=job["debug_port"], status=job["status"],
                running=job["running"], browser_open=job["browser_open"], phase=job["phase"],
                phase_label=PHASES.get(job["phase"], ""),
                step=_step(job["status"], job["running"], job["phase"], sale_at),
                last_log=job["last_log"], blocked_reason=job["blocked_reason"], summary=summary, sale_at=sale_at,
                renamable=job["id"] != "default", removable=job["id"] != "default"))
        return items

    def status(self, job_id: str) -> dict:
        native = call(self.app, "GET", self._path("/api/status", job_id))
        sale_at = self.registry._summary(self._job(job_id))["sale_at"]  # noqa: SLF001 - 威秀自己的資料夾
        phase = str(native.get("phase") or "")
        return status_snapshot(native, status=native["status"], running=native["running"], logs=native["logs"],
                               phase=phase, phase_label=PHASES.get(phase, ""),
                               step=_step(native["status"], native["running"], phase, sale_at),
                               blocked_reason=str(native.get("blocked_reason") or ""))

    def create_job(self, name: str = "") -> dict:
        return call(self.app, "POST", "/api/jobs", {"name": name} if name else {})

    def rename_job(self, job_id: str, name: str) -> dict:
        self._job(job_id)
        return call(self.app, "PATCH", f"/api/jobs/{quote(str(job_id), safe='')}", {"name": name})

    def delete_job(self, job_id: str) -> None:
        self._job(job_id)
        call(self.app, "DELETE", f"/api/jobs/{quote(str(job_id), safe='')}")

    def launch_browser(self, job_id: str, options: dict) -> dict:
        # 主要任務的埠可以在設定頁改；沒帶就用它存好的那個。
        port = options.get("attach_debug_port") or self.registry.browser_port(self._job(job_id))
        return call(self.app, "POST", self._path("/api/launch-handoff-browser", job_id), {"attach_debug_port": port})

    def focus_browser(self, job_id: str) -> dict:
        return call(self.app, "POST", self._path("/api/focus-browser", job_id), {})

    def start(self, job_id: str, payload: dict) -> dict:
        return call(self.app, "POST", self._path("/api/start", job_id), payload)

    def stop(self, job_id: str) -> dict:
        return call(self.app, "POST", self._path("/api/stop", job_id))

    def reset(self, job_id: str, options: dict) -> dict:
        return call(self.app, "POST", self._path("/api/reset", job_id), options)

    def running(self) -> bool:
        with self.registry.lock:
            controllers = [job.controller for job in self.registry.jobs.values()]
        return any(controller.snapshot()["running"] for controller in controllers)

    def discord(self) -> dict:
        return {"configured": bool(self.notifications.webhook), **self.notifications.preferences()}

    def apply_discord(self, preferences: dict) -> None:
        self.notifications.save_preferences(preferences)

    def apply_webhook(self, webhook: str, *, test: bool) -> bool:
        if test:
            return bool(asyncio.run(self.notifications.configure(webhook)))
        self.notifications.use_webhook(webhook)
        self.notifications.persist(webhook, self.notifications.env_path)
        return True
