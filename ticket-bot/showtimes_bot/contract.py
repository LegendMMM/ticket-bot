"""秀泰 BOT 對派遣板的合約轉接（合約見 ticket_bot.contract）。

秀泰自己的東西都在這個資料夾：流程在 ticket_bot.showtimes_takeover，控制台 API 在 web_app。
這個檔只做翻譯：把合約的動作轉成秀泰原本的 API，不改任何搶票行為。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from showtimes_bot import web_app
from ticket_bot.contract import BotError, call, focus_chrome, job_snapshot, status_snapshot

PAGE_FILTER = "showtimes.com.tw"
TEXTS = {
    "done": "已到確認訂單頁",
    "done_action": "到 Chrome 送出訂單",
    "running_hint": "正在執行搶票流程，到確認訂單頁就停止",
    "success_hint": "已停止點擊，請到 Chrome 送出訂單並付款",
    "alert_title": "已到確認訂單頁！",
    "alert_text": "機器人已停止點擊。請馬上到 Chrome 確認內容、送出訂單並付款。不要重新開始這個任務。",
    "blocked": "被秀泰擋下",
    "restart_warning": "這個任務已經到確認訂單頁、正在等你送出訂單。\n重新開始會讓 Chrome 離開這一頁，座位可能會被放掉。",
    "reset_label": "開新任務",
    "reset_title": "清掉這次的結果與紀錄、回到待命，準備搶下一場。Chrome 不會被動到",
    "reset_confirm": "這次的結果與紀錄會清掉，任務回到待命。\nChrome 不會被動到；還沒送出訂單的話，請先到 Chrome 完成再開始下一場。",
    "reset_confirm_title": "開新任務？",
    "reset_confirm_ok": "開新任務",
    "reset_danger": "",
    "delete_note": "只會移除這隻 bot 並釋放座位避讓紀錄，不會取消秀泰訂票或關閉 Chrome。",
    "chrome_open_hint": "在 Chrome 登入秀泰、打開要搶的場次頁，再按「抓場次」。",
    "chrome_closed_hint": "按「開啟 Chrome」，在新視窗登入秀泰並打開要搶的場次頁。",
}


def _set_env_value(path: Path, key: str, value: str) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [line for line in lines if line.partition("=")[0].strip() != key]
    if value:
        lines.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _status(native: str, running: bool) -> str:
    # 按停止後、流程收尾完成前仍是 running；當成「停止中」，避免重複按停止。
    return "stopping" if running and native == "stopped" else native


class ShowtimesBot:
    key = "s"
    label = "秀泰"
    legacy_port = 5050

    def __init__(self, config_path: str | Path = "showtimes_bot/config.yaml", *, port_open=None):
        self.app = web_app.create_app(str(config_path))
        self.manager = self.app.job_manager
        self.env_path = Path(self.app.config["SHOWTIMES_ENV_PATH"])
        self.port_open = port_open or web_app._is_local_port_open  # noqa: SLF001 - 秀泰自己的資料夾
        self.mounts = {"/s": self.app}

    def describe(self) -> dict:
        return {"key": self.key, "label": self.label, "panel": "custom", "panel_script": "/s/static/dispatch_panel.js",
                "legacy_port": self.legacy_port,
                "steps": [], "capabilities": ["quick_start", "rename", "delete", "reset"], "texts": TEXTS}

    def warning(self) -> str:
        return self.manager.registry_error or ""

    def _job(self, job_id: str):
        job_app = self.manager.get(str(job_id))
        if job_app is None:
            raise BotError("找不到任務。", 404)
        return job_app

    def _path(self, path: str, job_id: str) -> str:
        self._job(job_id)
        return path if str(job_id) == "default" else f"/jobs/{quote(str(job_id), safe='')}{path}"

    def jobs(self) -> list[dict]:
        web_app._cleanup_idle_seat_reservations(self.manager)  # noqa: SLF001
        with self.manager.lock:
            items = []
            for job_app in self.manager.apps.values():
                snapshot = self.manager.snapshot(job_app)
                logs = job_app.bot_state["logs"]
                snapshot["last_log"] = str(logs[-1]) if logs else ""
                items.append(snapshot)
        ports = sorted({item["debug_port"] for item in items})
        with ThreadPoolExecutor(max_workers=max(1, len(ports))) as pool:
            open_by_port = dict(zip(ports, pool.map(lambda port: bool(self.port_open(port)), ports)))
        # 要搶什麼（summary）存在瀏覽器，由秀泰的設定面板自己補上。
        return [job_snapshot(
            id=item["id"], name=item["name"], debug_port=item["debug_port"],
            status=_status(item["status"], item["running"]), running=item["running"],
            browser_open=open_by_port[item["debug_port"]], last_log=item["last_log"],
            renamable=True, removable=item["id"] != "default", extras={"reservation_count": item["reservation_count"]},
        ) for item in items]

    def status(self, job_id: str) -> dict:
        native = call(self.app, "GET", self._path("/api/status", job_id))
        return status_snapshot(native, status=_status(native["status"], native["running"]),
                               running=native["running"], logs=native["logs"])

    def create_job(self, name: str = "") -> dict:
        job = call(self.app, "POST", "/api/jobs", {"name": name})["job"]
        return {"id": job["id"], "name": job["name"], "debug_port": job["debug_port"]}

    def rename_job(self, job_id: str, name: str) -> dict:
        self._job(job_id)
        try:
            job = self.manager.rename(str(job_id), name)
        except ValueError as exc:
            raise BotError(str(exc), 400) from exc
        except (OSError, RuntimeError) as exc:
            raise BotError(self.manager.registry_error or "無法儲存任務名稱。", 500) from exc
        return {"id": job["id"], "name": job["name"], "debug_port": job["debug_port"]}

    def delete_job(self, job_id: str) -> None:
        self._job(job_id)
        call(self.app, "DELETE", f"/api/jobs/{quote(str(job_id), safe='')}")

    def launch_browser(self, job_id: str, options: dict) -> dict:
        port = options.get("debug_port") or self._job(job_id).config["SHOWTIMES_DEBUG_PORT"]
        return call(self.app, "POST", self._path("/api/launch-handoff-browser", job_id), {"debug_port": port})

    def focus_browser(self, job_id: str) -> dict:
        return focus_chrome(self._job(job_id).config["SHOWTIMES_DEBUG_PORT"], PAGE_FILTER, self.port_open)

    def start(self, job_id: str, payload: dict) -> dict:
        return call(self.app, "POST", self._path("/api/start", job_id), payload)

    def stop(self, job_id: str) -> dict:
        return call(self.app, "POST", self._path("/api/stop", job_id))

    def reset(self, job_id: str, options: dict) -> dict:
        return call(self.app, "POST", self._path("/api/reset", job_id), options)

    def running(self) -> bool:
        with self.manager.lock:
            return any(job_app.bot_state["running"] or job_app.start_lock.locked()
                       for job_app in self.manager.apps.values())

    def calm_ports(self) -> list[int]:
        """秀泰訂票頁有無限循環的 loading 動畫；回傳目前開著的 Chrome 讓派遣板暫停它（見 cinema_app.calm）。"""
        with self.manager.lock:
            ports = sorted({self.manager.snapshot(job_app)["debug_port"] for job_app in self.manager.apps.values()})
        return [port for port in ports if self.port_open(port)]

    def discord(self) -> dict:
        state = self.app.bot_state
        return {"configured": bool(state["discord_webhook_url"]), "enabled": bool(state["discord_enabled"]),
                "mention_user_id": str(state["discord_mention_user_id"] or "")}

    def apply_discord(self, preferences: dict) -> None:
        with self.manager.notification_lock:
            _set_env_value(self.env_path, "DISCORD_ENABLED", "true" if preferences["enabled"] else "false")
            _set_env_value(self.env_path, "DISCORD_MENTION_USER_ID", preferences["mention_user_id"])
            self.manager.update_notification_settings(discord_enabled=preferences["enabled"],
                                                      discord_mention_user_id=preferences["mention_user_id"])

    def apply_webhook(self, webhook: str, *, test: bool) -> bool:
        if test:
            call(self.app, "POST", "/api/notifications/discord", {"webhook_url": webhook})
            return True
        with self.manager.notification_lock:
            web_app._persist_discord_webhook_url(webhook, self.env_path)  # noqa: SLF001
        self.manager.update_notification_settings(discord_webhook_url=webhook)
        self.app.bot_state["discord_test_status"] = "sent"
        return True
