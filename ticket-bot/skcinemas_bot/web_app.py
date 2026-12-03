"""Local single-task console for the dedicated Shin Kong browser."""

from __future__ import annotations
from collections import deque
from copy import deepcopy
from datetime import datetime
import hmac
import secrets
import threading
from flask import Flask, jsonify, render_template, request
from . import browser
from .notifications import DiscordNotifier, TERMINAL

WEB_PORT = 5092
SERVICE = "skcinemas-assistant-v1"
DEFAULT_CONFIG = {
    "target": {},
    "count": 1,
    "interval": 5,
    "timeout": 0,
    "mode": "center",
    "preferred_row": "",
    "auto_next": False,
    "ticket_name": "全票",
}


class BusyError(ValueError):
    pass


def validate_config(payload):
    if not isinstance(payload, dict) or set(payload) - set(DEFAULT_CONFIG):
        raise ValueError("設定格式不正確。")
    config = deepcopy(DEFAULT_CONFIG)
    config.update(payload)
    for key, minimum, maximum in [
        ("count", 1, 4),
        ("interval", 3, 300),
        ("timeout", 0, 7200),
    ]:
        if type(config[key]) is not int or not minimum <= config[key] <= maximum:
            raise ValueError(f"{key} 必須介於 {minimum} 至 {maximum}。")
    if config["mode"] not in ("center", "right", "manual"):
        raise ValueError("請選擇有效的選位方式。")
    if (
        not isinstance(config["preferred_row"], str)
        or len(config["preferred_row"]) > 20
    ):
        raise ValueError("偏好排數格式不正確。")
    if (
        not isinstance(config["ticket_name"], str)
        or not config["ticket_name"].strip()
        or len(config["ticket_name"]) > 80
    ):
        raise ValueError("請輸入一般票種完整名稱（1 至 80 字）。")
    config["ticket_name"] = config["ticket_name"].strip()
    if type(config["auto_next"]) is not bool:
        raise ValueError("自動下一步必須為布林值。")
    if not isinstance(config["target"], dict) or not config["target"]:
        raise ValueError("請先讀取目前座位圖。")
    from .flow import validate_config as validate_flow

    return validate_flow(config)


class Controller:
    def __init__(self, notifier=None):
        self.notifier = notifier or DiscordNotifier()
        self.discord_delivery = 'not_sent'
        self.lock = threading.RLock()
        self.busy = self.running = False
        self.stop_event = threading.Event()
        self.thread = None
        self.target = None
        self.config = deepcopy(DEFAULT_CONFIG)
        self.result = {
            "status": "idle",
            "message": "開啟專用 Chrome，在官網選好場次，再讀取目前座位圖。",
        }
        self.events = deque(maxlen=80)

    def snapshot(self):
        with self.lock:
            return deepcopy(
                {
                    **self.result,
                    "service": SERVICE,
                    "running": self.running,
                    "busy": self.busy,
                    "config": self.config,
                    "target": self.target,
                    "events": list(self.events),
                    "discord": {**self.notifier.public_status(), 'delivery': self.discord_delivery},
                }
            )

    def publish(self, result):
        with self.lock:
            self.result = dict(result)
            self.events.append(
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "message": str(result.get("message", result.get("status", ""))),
                }
            )

    def exclusive(self, action):
        with self.lock:
            if self.busy or self.running:
                raise BusyError("已有操作執行中，請先停止或等候完成。")
            self.busy = True
        try:
            return action()
        finally:
            with self.lock:
                self.busy = False

    def inspect(self):
        def action():
            with self.lock:
                self.target = None
            browser.verify_browser()
            from .flow import inspect_page

            result = inspect_page()
            target = result.get("target")
            if isinstance(target, dict) and target:
                with self.lock:
                    self.target = deepcopy(target)
            return result

        return self.exclusive(action)

    def test_discord(self):
        def action():
            delivery = self.notifier.deliver(deepcopy(self.config), {}, test=True)
            with self.lock:
                self.discord_delivery = delivery
            return {'delivery': delivery}
        return self.exclusive(action)

    def start(self, payload):
        config = validate_config(payload)
        with self.lock:
            if self.busy or self.running:
                raise BusyError("已有操作執行中，請先停止或等候完成。")
            if not self.target or config["target"] != self.target:
                raise ValueError("場次與上次讀取不符，請重新讀取目前座位圖。")
            browser.verify_browser()
            self.config = deepcopy(config)
            self.stop_event.clear()
            self.running = True
            self.events.clear()
            self.discord_delivery = 'not_sent'
            self.publish(
                {"status": "starting", "message": "正在連線至新光專用 Chrome。"}
            )
            self.thread = threading.Thread(
                target=self.worker, daemon=True, name="skcinemas-worker"
            )
            try:
                self.thread.start()
            except Exception:
                self.running = False
                raise

    def worker(self):
        try:
            from .flow import run

            result = run(deepcopy(self.config), self.stop_event, self.publish)
            if isinstance(result, dict) and result != self.result:
                self.publish(result)
        except Exception:
            self.publish(
                {
                    "status": "error",
                    "message": "操作未完成，已停止。請檢查官網目前頁面。",
                }
            )
        finally:
            with self.lock:
                result, config = deepcopy(self.result), deepcopy(self.config)
                notify = result.get('status') in TERMINAL
                if notify:
                    self.discord_delivery = 'sending'
            if notify:
                try:
                    delivery = self.notifier.deliver(config, result)
                except Exception:
                    delivery = 'failed'
                with self.lock:
                    self.discord_delivery = delivery
            with self.lock:
                self.running = False

    def stop(self):
        with self.lock:
            if self.running:
                self.stop_event.set()
                if self.result.get('status') in TERMINAL:
                    return
                self.publish(
                    {
                        "status": "stopping",
                        "message": "正在停止，等候目前操作結束；官網頁面會保留。",
                    }
                )


def create_app(controller=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    service = controller or Controller()
    token = secrets.token_urlsafe(32)
    app.controller, app.csrf_token = service, token
    hosts = {"127.0.0.1:5092", "localhost:5092"}
    origins = {f"http://{host}" for host in hosts}

    @app.before_request
    def protect():
        if request.host not in hosts:
            return jsonify(error="僅接受本機 5092 控制台。"), 403
        origin = request.headers.get("Origin")
        if origin and origin not in origins:
            return jsonify(error="拒絕其他網站的請求。"), 403
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if origin not in origins or request.headers.get("Sec-Fetch-Site") not in {
                None,
                "same-origin",
                "none",
            }:
                return jsonify(error="請從本機控制台操作。"), 403
            if not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), token):
                return jsonify(error="控制台驗證失敗，請重新整理頁面。"), 403
            if not request.is_json:
                return jsonify(error="請使用 JSON 提交設定。"), 415

    @app.after_request
    def headers(response):
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            }
        )
        return response

    @app.errorhandler(ValueError)
    def invalid(error):
        return jsonify(error=str(error)), 409 if isinstance(error, BusyError) else 400

    @app.errorhandler(500)
    def unexpected(error):
        return jsonify(error="操作未完成，請檢查專用瀏覽器。"), 500

    @app.get("/")
    def index():
        return render_template("index.html", csrf_token=token)

    @app.get("/api/status")
    def status():
        return jsonify(service.snapshot())

    @app.post("/api/browser")
    def launch():
        return jsonify(message=service.exclusive(browser.launch_browser))

    @app.post("/api/inspect")
    def inspect():
        return jsonify(service.inspect())

    @app.post("/api/start")
    def start():
        service.start(request.get_json())
        return jsonify(service.snapshot())

    @app.post("/api/stop")
    def stop():
        service.stop()
        return jsonify(service.snapshot())

    @app.post('/api/discord/test')
    def discord_test():
        return jsonify(service.test_discord())

    return app


if __name__ == "__main__":
    create_app().run(
        host="127.0.0.1", port=WEB_PORT, debug=False, use_reloader=False, threaded=True
    )
