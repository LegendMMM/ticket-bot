from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import hmac
import json
from pathlib import Path
import secrets
import sys
import threading

from flask import Flask, jsonify, render_template, request

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "src"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from miramar_bot import browser  # noqa: E402
from miramar_bot.notifications import DiscordNotifier, TERMINAL  # noqa: E402

WEB_PORT = 5080
DEFAULT_CONFIG = {
    "target_url": "",
    "target_mode": "url",
    "movie_name": "",
    "show_date": "",
    "show_time": "",
    "ticket_type": "活動票",
    "ticket_count": 1,
    "seat_mode": "center",
    "anchor": "",
    "allow_split": False,
    "wait_seconds": 5,
    "sale_time": "",
}


def _core():
    from ticket_bot.miramar_takeover import MiramarConfig, MiramarFlow, inspect_browser

    return MiramarConfig, MiramarFlow, inspect_browser


def _current_config(payload):
    """Discard the retired global timeout from saved settings and older tabs."""
    if not isinstance(payload, dict):
        raise ValueError("任務設定格式不正確。")
    return {key: value for key, value in payload.items() if key != "max_wait_seconds"}


class BusyError(ValueError):
    pass


class Controller:
    def __init__(self, config_path: Path, notifier=None, *, managed_browser=None, job_id="default", job_name="預設任務", coordinator=None):
        self.browser = managed_browser or browser
        self.job_id = job_id
        self.job_name = job_name
        self.coordinator = coordinator
        self.config_path = config_path
        self.lock = threading.RLock()
        self.running = False
        self.inspecting = False
        self.flow = None
        self.thread = None
        self.notifier = notifier or DiscordNotifier(config_path.with_name('miramar-discord.json'))
        try:
            self.notifier.job_ref = f'm:{job_id}'
        except AttributeError:
            pass
        self.discord_delivery = 'not_sent'
        self.discord_test_delivery = 'not_tested'
        self.notification_thread = None
        self.run_id = 0
        self.events = deque(maxlen=60)
        self.config = dict(DEFAULT_CONFIG)
        self.result = {"status": "idle", "message": "尚未啟動。請先開啟專用 Chrome 並手動登入。", "details": {}}
        if config_path.is_file():
            try:
                config_class, _, _ = _core()
                saved = _current_config(json.loads(config_path.read_text(encoding="utf-8")))
                self.config = _current_config(config_class.from_dict(saved).to_dict())
            except (ValueError, TypeError, OSError, ImportError):
                self.result["message"] = "上次設定無法載入，請重新讀取場次並設定。"

    def _idle(self):
        if self.running or self.inspecting:
            raise BusyError("目前工作尚未結束，請等待或先停止任務。")

    def snapshot(self):
        with self.lock:
            return {
                **self.result,
                "running": self.running,
                "inspecting": self.inspecting,
                "config": dict(self.config),
                "events": list(self.events),
                "cdp_port": self.browser.CDP_PORT,
                "job_id": self.job_id, "job_name": self.job_name,
                "features": ["discover_showtime"],
                "discord": {**self.notifier.public_status(), "delivery": self.discord_delivery,
                            "test_delivery": self.discord_test_delivery},
            }

    def on_status(self, result):
        with self.lock:
            self.result = {
                "status": str(result.get("status", "running")),
                "message": str(result.get("message", "")),
                "details": result.get("details") or {},
            }
            if not self.events or any(self.events[-1][key] != self.result[key] for key in ("status", "message")):
                self.events.append({
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "status": self.result["status"],
                    "message": self.result["message"],
                })

    def launch(self):
        with self.lock:
            self._idle()
            self.inspecting = True
        try:
            return self.browser.launch_browser()
        finally:
            with self.lock:
                self.inspecting = False

    def inspect(self):
        with self.lock:
            self._idle()
            self.inspecting = True
        try:
            self.browser.verify_managed_browser()
            _, _, inspect = _core()
            return asyncio.run(inspect(cdp_url=self.browser.CDP_URL))
        finally:
            with self.lock:
                self.inspecting = False

    def _save(self, config):
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.config_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.config_path)

    def start(self, payload):
        with self.lock:
            self._idle()
            config_class, flow_class, _ = _core()
            config = config_class.from_dict(_current_config(payload))
            self.browser.verify_managed_browser()
            normalized = _current_config(config.to_dict())
            self._save(normalized)
            self.config = normalized
            self.flow = flow_class(config, on_status=self.on_status, cdp_url=self.browser.CDP_URL,
                                   coordinator=self.coordinator, job_id=self.job_id)
            self.running = True
            self.run_id += 1
            self.discord_delivery = 'not_sent'
            self.events.clear()
            self.on_status({"status": "starting", "message": "正在連線至美麗華專用 Chrome。"})
            self.thread = threading.Thread(target=self._worker, daemon=True, name="miramar-worker")
            self.thread.start()

    def _worker(self):
        with self.lock:
            run_id = self.run_id
            config = {**self.config, "job_name": self.job_name}
        try:
            result = asyncio.run(self.flow.run())
            self.on_status(result)
        except Exception:
            # Exceptions can contain page HTML, session data, or personal inputs.
            self.on_status({"status": "error", "message": "任務發生未預期錯誤，已停止。請檢查瀏覽器目前頁面。"})
        finally:
            with self.lock:
                self.running = False
                self.flow = None
                result = dict(self.result)
                if result['status'] in TERMINAL:
                    self.discord_delivery = 'sending'
                    self.notification_thread = threading.Thread(
                        target=self._deliver, args=(config, result, run_id), daemon=True,
                        name='miramar-discord',
                    )
                    self.notification_thread.start()

    def _deliver(self, config, result, run_id):
        try:
            delivery = self.notifier.deliver(config, result)
        except Exception:
            delivery = 'failed'
        with self.lock:
            if self.run_id == run_id:
                self.discord_delivery = delivery

    def configure_discord(self, payload):
        with self.lock:
            self._idle()
            if self.notification_thread and self.notification_thread.is_alive():
                raise BusyError('Discord 正在發送，請稍後再儲存。')
            self.notifier.configure(payload)
            return self.notifier.public_status()

    def test_discord(self):
        with self.lock:
            self._idle()
            if self.notification_thread and self.notification_thread.is_alive():
                raise BusyError('Discord 正在發送，請稍後再測試。')
            self.inspecting = True
        try:
            try:
                # Deliberately exclude the previous booking's movie and seats.
                delivery = self.notifier.deliver({}, {}, test=True)
            except Exception:
                delivery = 'failed'
            with self.lock:
                self.discord_test_delivery = delivery
            return {'delivery': delivery}
        finally:
            with self.lock:
                self.inspecting = False

    def stop(self):
        with self.lock:
            if not self.running or self.flow is None:
                return
            if self.result['status'] in TERMINAL:
                return
            self.flow.request_stop()
            self.on_status({"status": "stopping", "message": "正在停止，等候目前操作安全結束。請稍候檢查瀏覽器座位狀態。"})


def create_app(config_path: str | Path | None = None, *, notifier=None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    token = secrets.token_urlsafe(32)
    controller = Controller(Path(config_path) if config_path else browser.app_data_dir() / "miramar-config.json", notifier)
    from miramar_bot.multi_jobs import JobManager
    manager = JobManager(controller, Controller)
    app.job_manager = manager
    app.controller = controller
    app.csrf_token = token
    local_hosts = {"127.0.0.1:5080", "localhost:5080"}
    origins = {f"http://{host}" for host in local_hosts}

    @app.before_request
    def local_request_only():
        if request.host not in local_hosts:
            return jsonify(error="僅接受本機 5080 控制台。"), 403
        origin = request.headers.get("Origin")
        if origin and origin not in origins:
            return jsonify(error="拒絕其他網站的請求。"), 403
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(supplied, token):
                return jsonify(error="控制台驗證失敗，請重新整理頁面。"), 403
            if not request.is_json:
                return jsonify(error="請使用控制台提交設定。"), 415

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.errorhandler(ValueError)
    def invalid_request(error):
        return jsonify(error=str(error)), 409 if isinstance(error, BusyError) else 400

    @app.errorhandler(500)
    def internal_error(_error):
        return jsonify(error="控制台操作未完成。請確認專用 Chrome 與設定後重試。"), 500

    def selected():
        return manager.get(request.args.get("job", "default"))

    @app.get("/api/jobs")
    def jobs():
        return jsonify(jobs=manager.snapshots(), error=manager.error)

    @app.post("/api/jobs")
    def add_job():
        payload = request.get_json()
        if not isinstance(payload, dict) or set(payload) - {"name", "copy_from"}:
            raise ValueError("任務資料格式錯誤。")
        return jsonify(manager.create(payload.get("name", "新任務"), payload.get("copy_from")))

    @app.post("/api/jobs/release")
    def release_job():
        payload = request.get_json()
        if not isinstance(payload, dict) or payload.get("confirmed") is not True:
            raise ValueError("請先確認官網已取消或釋放座位。")
        current = selected()
        with current.lock:
            current._idle()
            manager.coordinator.release(current.job_id)
        return jsonify(released=True)

    @app.get("/")
    def index():
        selected()
        return render_template("index.html", csrf_token=token)

    @app.get("/api/status")
    def status():
        return jsonify(selected().snapshot())

    @app.post("/api/browser")
    def launch():
        return jsonify(message=selected().launch())

    @app.post("/api/inspect")
    def inspect():
        return jsonify(selected().inspect())

    @app.post("/api/start")
    def start():
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise ValueError("任務設定格式不正確。")
        selected().start(payload)
        return jsonify(selected().snapshot())

    @app.post("/api/stop")
    def stop():
        selected().stop()
        return jsonify(selected().snapshot())

    @app.post('/api/discord/settings')
    def discord_settings():
        return jsonify(selected().configure_discord(request.get_json()))

    @app.post('/api/discord/test')
    def discord_test():
        return jsonify(selected().test_discord())

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=WEB_PORT, debug=False, use_reloader=False)
