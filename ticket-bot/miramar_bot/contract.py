"""美麗華 BOT 對派遣板的合約轉接（合約見 ticket_bot.contract）。

美麗華自己的東西都在這個資料夾：流程在 ticket_bot.miramar_takeover，任務控制在 web_app.Controller。
這個檔只做翻譯：直接用美麗華原本的 Controller／JobManager，不改任何搶票行為。
設定畫面不另外寫，交給派遣板的通用面板照 FIELDS 畫出來。
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from miramar_bot import browser, notifications
from miramar_bot.multi_jobs import JobManager
from miramar_bot.web_app import DEFAULT_CONFIG, BusyError, Controller
from ticket_bot.contract import BotError, focus_chrome, job_snapshot, status_snapshot
from ticket_bot.miramar_takeover.models import TAIPEI, canonical_ticket_url, parse_sale_time

PAGE_FILTER = "miramarcinemas.tw"
STEPS = ["等開賣", "找場次", "票種", "選位", "確認訂單", "付款頁"]
STEP_OF = {"starting": 0, "waiting_sale": 0, "waiting_target": 1, "target_locked": 1, "waiting_tickets": 2,
           "selecting_tickets": 2, "waiting_seats": 3, "selecting_seats": 3, "waiting_manual_seats": 3,
           "awaiting_confirmation": 4, "checking_confirmation": 4, "submitting_confirmation": 4,
           "awaiting_payment": 5}
PHASES = {
    "idle": "尚未啟動", "starting": "準備中", "running": "執行中", "waiting": "等待中", "waiting_sale": "等待開賣",
    "waiting_target": "等待目標場次", "target_locked": "已找到目標場次", "waiting_tickets": "等待活動票開放",
    "selecting_tickets": "選票中", "waiting_seats": "等待符合的座位", "selecting_seats": "選位中",
    "waiting_manual_seats": "等待手動選位", "awaiting_manual_seats": "等待手動選位",
    "awaiting_confirmation": "正在自動核對訂單與條款", "checking_confirmation": "等待確認頁總價載入",
    "submitting_confirmation": "正在送出訂票確認並等待轉址", "awaiting_payment": "付款畫面已核對，尚未付款",
    "login_required": "請手動登入", "awaiting_login": "請手動登入", "needs_attention": "需人工處理",
    "blocked": "需人工處理", "stopping": "正在停止", "stopped": "已停止", "error": "已停止：發生錯誤",
    "timed_out": "等待逾時", "timeout": "等待逾時",
}
NEEDS_YOU = {"login_required", "awaiting_login", "needs_attention", "blocked"}
FAILED = {"error", "timed_out", "timeout"}
PAGES = {
    "timetable": "場次列表：點選下面的場次可帶入網址", "tickets": "已讀取票種頁", "seats": "目前在選位頁",
    "confirmation": "目前在確認頁，尚未付款", "payment_redirect": "付款轉址中，尚未核對付款畫面",
    "payment": "目前在綠界付款頁，尚未付款", "login_required": "請先在專用 Chrome 手動登入", "loading": "頁面載入中",
    "unavailable": "票種尚未開放或頁面不完整", "needs_attention": "請查看 Chrome 畫面",
    "unknown": "請開啟場次列表或票種頁", "wrong_site": "請開啟美麗華官網",
}
TEXTS = {
    "done": "已到付款頁",
    "done_action": "到 Chrome 付款",
    "running_hint": "核對場次、座位與金額後送出一次確認，到綠界付款頁就停止",
    "success_hint": "付款畫面已核對，尚未付款。請到 Chrome 自行完成付款",
    "alert_title": "已到付款頁！",
    "alert_text": "綠界付款畫面的商店、商品與金額已核對，目前尚未付款。請馬上到美麗華專用 Chrome 檢查資料並自行完成付款。不要重新開始這個任務。",
    "blocked": "需要你處理",
    "restart_warning": "這個任務已經到付款頁、正在等你付款。\n重新開始會讓 Chrome 離開付款頁，座位可能會被放掉。",
    "reset_label": "開新任務",
    "reset_title": "清掉這次的結果與紀錄、回到待命，準備搶下一場。Chrome 與座位避讓紀錄不會被動到",
    "reset_confirm": "這次的結果與紀錄會清掉，任務回到待命。\nChrome 不會被動到，座位避讓紀錄也會保留；還沒付款的話，請先到 Chrome 完成再開始下一場。",
    "reset_confirm_title": "開新任務？",
    "reset_confirm_ok": "開新任務",
    "reset_danger": "",
    "delete_note": "只會從清單移除並清掉它的座位避讓紀錄；不會取消美麗華訂票、也不會關閉 Chrome，Chrome 的登入資料會保留。",
    "chrome_open_hint": "在美麗華專用 Chrome 登入並打開要搶的場次票種頁，再按「讀取場次」。",
    "chrome_closed_hint": "按「開啟 Chrome」，在新視窗登入美麗華並打開要搶的場次頁。",
    "inspect_label": "讀取場次",
}
_DISCOVER, _URL = {"target_mode": "discover"}, {"target_mode": "url"}
FIELDS = [
    {"key": "target_mode", "label": "搶票模式", "type": "select", "group": "目標場次",
     "options": [{"value": "url", "label": "已有場次連結"}, {"value": "discover", "label": "開賣找場次"}],
     "hint": "指定場次或活動票尚未開放時持續等待，不會改選其他場次或票種。"},
    {"key": "target_url", "label": "場次票種頁網址", "type": "url", "show_if": _URL, "required": True,
     "placeholder": "貼上美麗華場次連結，或按「讀取場次」帶入"},
    {"key": "movie_name", "label": "想搶的場次／電影完整名稱", "type": "text", "show_if": _DISCOVER, "required": True,
     "maxlength": 200, "placeholder": "例如 挖掘者_特別場",
     "hint": "請依公告填寫完整中文名稱，包含「特別場」等標示；不會用模糊關鍵字改選其他電影。"},
    {"key": "show_date", "label": "觀影日期", "type": "date", "show_if": _DISCOVER, "required": True},
    {"key": "show_time", "label": "場次時間", "type": "time", "show_if": _DISCOVER, "required": True,
     "hint": "先在專用 Chrome 登入並停在場次列表。到開賣時間刷新尋找；找到唯一相符場次才接續選票。"},
    {"key": "ticket_count", "label": "張數", "type": "select", "group": "票數與座位",
     "options": [{"value": str(count), "label": f"{count} 張"} for count in range(1, 7)]},
    {"key": "ticket_type", "label": "票種", "type": "text", "required": True, "maxlength": 120,
     "hint": "按「讀取場次」後可從清單選完整票種名稱。"},
    {"key": "seat_mode", "label": "選位模式", "type": "select",
     "options": [{"value": "center", "label": "自動中央（優先連號）"}, {"value": "first", "label": "搶票模式（右上優先）"},
                 {"value": "manual", "label": "手動選位"}]},
    {"key": "anchor", "label": "偏好座位（選填）", "type": "text", "show_if": {"seat_mode": "center"}, "maxlength": 8,
     "placeholder": "例如 G12", "hint": "自動中央模式會優先靠近指定座位。"},
    {"key": "allow_split", "label": "允許分散座位", "type": "checkbox"},
    {"key": "sale_time", "label": "開賣時間（台灣時間）", "type": "datetime-local", "group": "開賣時間與重試",
     "hint": "開賣找場次模式必填；已有連結模式可留空立即開始。"},
    {"key": "wait_seconds", "label": "等待重試間隔（秒）", "type": "number", "min": 2, "max": 60, "required": True,
     "hint": "等待場次與座位沒有時間上限，直到符合條件或你按停止。"},
]
ACTIONS = [{"key": "release", "label": "清除座位避讓紀錄",
            "confirm": "請先在官網取消或確認訂單已失效。清除紀錄不會替你取消訂單。\n確定座位已釋放？"}]


@contextmanager
def _translated():
    """美麗華用 ValueError 表示拒絕；翻成合約的 BotError。"""
    try:
        yield
    except BusyError as exc:
        raise BotError(str(exc), 409) from exc
    except ValueError as exc:
        raise BotError(str(exc), 400) from exc


def _status(native: str, running: bool) -> str:
    if native == "awaiting_payment":
        return "success"
    if native == "stopping":
        return "stopping"
    if native in NEEDS_YOU or native in FAILED:
        return "error"
    if running:
        return "starting" if native == "starting" else "running"
    return "stopped" if native == "stopped" else "idle"


def _step(native: str, running: bool) -> int:
    return STEP_OF.get(native, -1) if running or native == "awaiting_payment" else -1


def _sale(config: dict):
    try:
        return parse_sale_time(str(config.get("sale_time") or ""))
    except ValueError:
        return None


def _wanted(state: dict) -> str:
    config, details = state["config"], state.get("details") or {}
    if config.get("target_mode") == "discover":
        target = " ".join(str(config.get(key) or "") for key in ("movie_name", "show_date", "show_time")).strip()
    else:
        target = " ".join(str(details.get(key) or "") for key in ("movie", "date", "time")).strip()
        target = target or ("指定的場次連結" if config.get("target_url") else "")
    if not target:
        return ""
    return f"{target} · {config.get('ticket_count', 1)} 張{config.get('ticket_type', '')}"


def start_payload(values: dict) -> dict:
    """把通用面板送來的表單值整理成美麗華的設定（跟它原本控制台送出前做的整理相同）。"""
    if not isinstance(values, dict):
        raise BotError("任務設定格式不正確。")
    data = {key: values.get(key, default) for key, default in DEFAULT_CONFIG.items()}
    for key, default in DEFAULT_CONFIG.items():
        if isinstance(default, str):
            data[key] = str(data[key] if data[key] is not None else "").strip()
    try:
        data["ticket_count"] = int(str(data["ticket_count"]).strip())
        wait = float(str(data["wait_seconds"]).strip())
    except ValueError as exc:
        raise BotError("張數與等待重試間隔請填數字。") from exc
    data["wait_seconds"] = int(wait) if wait.is_integer() else wait
    data["allow_split"] = data["allow_split"] is True
    sale = data["sale_time"]
    if sale and not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", sale):   # 表單給的是沒有時區的台灣時間
        data["sale_time"] = sale + (":00" if len(sale) == 16 else "") + "+08:00"
    if data["target_mode"] == "discover":
        data["target_url"] = ""
    else:
        data["movie_name"] = data["show_date"] = data["show_time"] = ""
    if data["seat_mode"] != "center":
        data["anchor"] = ""
    return data


class MiramarBot:
    key = "m"
    label = "美麗華"
    legacy_port = 5080
    mounts: dict = {}      # 美麗華自己的控制台有綁 5080 的來源檢查，不掛進派遣板；設定走通用面板。

    def __init__(self, config_path: str | Path | None = None, *, port_open=None, env_path: str | Path | None = None):
        path = Path(config_path) if config_path else browser.app_data_dir() / "miramar-config.json"
        env = Path(env_path) if env_path else notifications.ENV_PATH    # Discord 預設沿用秀泰的設定檔

        def controller(job_path, **options):
            notifier = notifications.DiscordNotifier(Path(job_path).with_name("miramar-discord.json"), env)
            return Controller(Path(job_path), notifier, **options)

        self.manager = JobManager(controller(path), controller)
        self.port_open = port_open or browser.port_is_open

    def describe(self) -> dict:
        return {"key": self.key, "label": self.label, "panel": "schema", "legacy_port": self.legacy_port,
                "steps": STEPS, "capabilities": ["rename", "delete", "reset", "inspect"], "texts": TEXTS, "fields": FIELDS,
                "actions": ACTIONS}

    def warning(self) -> str:
        return self.manager.error

    def _job(self, job_id: str):
        try:
            return self.manager.get(str(job_id))
        except ValueError as exc:
            raise BotError(str(exc), 404) from exc

    def jobs(self) -> list[dict]:
        with self.manager.lock:
            states = [(job_id, job.snapshot(), self.manager.coordinator.count_for_job(job_id))
                      for job_id, job in self.manager.jobs.items()]
        ports = sorted({state["cdp_port"] for _, state, _ in states})
        with ThreadPoolExecutor(max_workers=max(1, len(ports))) as pool:
            open_by_port = dict(zip(ports, pool.map(lambda port: bool(self.port_open(port)), ports)))
        items = []
        for job_id, state, claims in states:
            native, running = state["status"], state["running"]
            sale = _sale(state["config"])
            upcoming = sale and (running or sale > datetime.now(TAIPEI))
            items.append(job_snapshot(
                id=job_id, name=state["job_name"], debug_port=state["cdp_port"], status=_status(native, running),
                running=running, browser_open=open_by_port[state["cdp_port"]], phase=native,
                phase_label=PHASES.get(native, ""), step=_step(native, running),
                last_log=state["events"][-1]["message"] if state["events"] else "",
                blocked_reason=state["message"] if native in NEEDS_YOU else "", summary=_wanted(state),
                sale_at=sale.strftime("%Y-%m-%d %H:%M") if upcoming else "", renamable=job_id != "default",
                removable=job_id != "default", extras={"claims": claims}))
        return items

    def status(self, job_id: str) -> dict:
        job = self._job(job_id)
        state = job.snapshot()
        native, running = state["status"], state["running"]
        summary = (state.get("details") or {}).get("summary")
        lines = summary if isinstance(summary, list) else [summary] if isinstance(summary, str) else []
        claims = self.manager.coordinator.count_for_job(job.job_id)
        # 訊息平常已經在紀錄的最後一行；還沒有紀錄時（剛開、剛重置）才單獨顯示。
        detail = lines if lines else ([] if state["events"] else [state["message"]])
        return status_snapshot(
            {"native_status": native, "inspecting": state["inspecting"], "claims": claims},
            status=_status(native, running), running=running,
            logs=[f"[{event['time']}] {event['message']}" for event in state["events"]],
            phase=native, phase_label=PHASES.get(native, ""), step=_step(native, running),
            blocked_reason=state["message"] if native in NEEDS_YOU else "",
            detail="\n".join(str(line) for line in detail if line),
            note=f"同場次避讓中的座位：{claims} 個" if claims else "")

    def settings(self, job_id: str) -> dict:
        """目前存的設定。過期的開賣時間不帶回來，避免不小心沿用舊日期。"""
        job = self._job(job_id)
        with job.lock:
            config, running = dict(job.config), job.running
        sale = _sale(config)
        keep = sale and (running or sale > datetime.now(TAIPEI))
        config["sale_time"] = sale.strftime("%Y-%m-%dT%H:%M") if keep else ""
        config["ticket_count"] = str(config.get("ticket_count", 1))
        return config

    def create_job(self, name: str = "") -> dict:
        with _translated():
            item = self.manager.create(str(name).strip() or f"美麗華任務 {len(self.manager.jobs) + 1}")
        return {"id": item["id"], "name": item["name"], "debug_port": item["port"]}

    def rename_job(self, job_id: str, name: str) -> dict:
        self._job(job_id)
        with _translated():
            item = self.manager.rename(str(job_id), name)
        return {"id": item["id"], "name": item["name"]}

    def delete_job(self, job_id: str) -> None:
        self._job(job_id)
        with _translated():
            self.manager.delete(str(job_id))

    def launch_browser(self, job_id: str, options: dict) -> dict:
        job = self._job(job_id)
        with _translated():
            message = job.launch()
        return {"status": "launched", "message": message, "debug_port": job.browser.CDP_PORT}

    def focus_browser(self, job_id: str) -> dict:
        return focus_chrome(self._job(job_id).browser.CDP_PORT, PAGE_FILTER, self.port_open)

    def inspect(self, job_id: str) -> dict:
        """讀專用 Chrome 目前的頁面：帶入場次網址、列出可選的場次與票種。"""
        job = self._job(job_id)
        with _translated():
            page = job.inspect()
        identity = page.get("identity") or {}
        values = {"target_url": page["url"]} if page.get("url") and identity.get("movie_id") and identity.get("session") else {}
        choices = []
        for show in page.get("showtimes") or []:
            try:
                url = canonical_ticket_url(show.get("url", ""))
            except (ValueError, TypeError, AttributeError):
                continue
            label = " · ".join(str(show.get(key) or "") for key in ("movie", "date", "time") if show.get(key))
            choices.append({"label": label or "場次票種頁", "values": {"target_url": url, "ticket_type": "活動票"}})
        message = str(page.get("message") or "")
        summary = " · ".join(str(part) for part in (page.get("movie"), page.get("date"), page.get("time"),
                                                    message or PAGES.get(page.get("state"), "無法辨識頁面")) if part)
        return {"summary": summary, "values": values, "choices": choices,
                "choices_hint": "點選場次會帶入網址；之後請在專用 Chrome 開啟該場次，再讀取一次票種。" if choices else "",
                "options": {"ticket_type": [str(ticket.get("name")) for ticket in page.get("tickets") or []
                                            if ticket.get("name")]}}

    def start(self, job_id: str, payload: dict) -> dict:
        job = self._job(job_id)
        with _translated():
            job.start(start_payload(payload.get("settings", payload) if isinstance(payload, dict) else payload))
        return {"status": "started", "message": "已開始接手。"}

    def stop(self, job_id: str) -> dict:
        job = self._job(job_id)
        if not job.running:
            raise BotError("目前沒有執行中的任務。", 400)
        job.stop()
        return {"status": "stopping", "message": "正在停止，等候目前操作安全結束。"}

    def reset(self, job_id: str, options: dict) -> dict:
        job = self._job(job_id)
        with job.lock, _translated():
            job._idle()  # noqa: SLF001 - 美麗華自己的資料夾
            job.result = {"status": "idle", "message": "已清除上一次的結果。", "details": {}}
            job.events.clear()
        return {"status": "reset", "message": "已回到待命。Chrome 與座位避讓紀錄沒有變動。", "navigated": False}

    def action(self, job_id: str, key: str) -> dict:
        job = self._job(job_id)
        if key != "release":
            raise BotError("美麗華沒有這個動作。", 404)
        with job.lock, _translated():
            job._idle()  # noqa: SLF001
            self.manager.coordinator.release(job.job_id)
        return {"message": "已清除這個任務的座位避讓紀錄。"}

    def running(self) -> bool:
        with self.manager.lock:
            return any(job.running for job in self.manager.jobs.values())

    def discord(self) -> dict:
        status = self.manager.jobs["default"].notifier.public_status()
        return {"configured": bool(status["configured"]), "enabled": bool(status["enabled"]), "mention_user_id": ""}

    def apply_discord(self, preferences: dict) -> None:
        # Webhook 與要標記的人沿用秀泰的設定檔；這裡只把開關同步到每個任務，
        # 免得它之前在自己控制台存的開關跟派遣板不一致。
        with self.manager.lock:
            jobs = list(self.manager.jobs.values())
        for job in jobs:
            try:
                job.notifier.configure({"enabled": preferences["enabled"],
                                        "mention_enabled": bool(preferences["mention_user_id"])})
            except ValueError as exc:
                raise BotError(str(exc), 500) from exc

    def apply_webhook(self, webhook: str, *, test: bool) -> bool:
        return True     # 沿用秀泰設定檔裡的 Webhook；美麗華自己另外存的專用 Webhook 不覆蓋。
