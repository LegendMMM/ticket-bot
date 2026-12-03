"""Loopback-only control panel for the THSR booking assistant."""
from __future__ import annotations

import json
from pathlib import Path
import secrets
import threading
import time

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from .core import STATIONS, BookingConfig
from .monitor import MonitorConfig
from .kkday import KkdayMonitor
from .discord_notify import DiscordNotifier
from .runner import BookingRunner

ROOT = Path(__file__).resolve().parent
SERVICE = "thsr-booking-assistant-v1"
ORIGIN = "http://127.0.0.1:5090"


def create_app(runner=None, settings_path=None, monitor=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    service = runner if runner is not None else BookingRunner()
    seat_monitor = monitor if monitor is not None else KkdayMonitor(notifier=DiscordNotifier())
    path = Path(settings_path) if settings_path is not None else ROOT / "state" / "settings.json"
    tokens = {}
    lock = threading.RLock()
    app.extensions["booking_runner"] = service
    app.extensions["seat_monitor"] = seat_monitor

    def saved_config():
        try:
            return BookingConfig.from_dict(json.loads(path.read_text(encoding="utf-8"))).as_dict()
        except (OSError, ValueError, TypeError):
            return BookingConfig.defaults().as_dict()

    def snapshot():
        result = dict(service.snapshot())
        result["service"] = SERVICE
        return result

    @app.before_request
    def protect_local_control():
        if request.host != "127.0.0.1:5090":
            return jsonify(error="請使用 http://127.0.0.1:5090 開啟控制台。"), 403
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.get("Origin") != ORIGIN:
                return jsonify(error="來源驗證失敗，請從本機控制台操作。"), 403
            if request.headers.get("Sec-Fetch-Site") not in {None, "same-origin", "none"}:
                return jsonify(error="不接受跨網站操作。"), 403
            if not request.is_json:
                return jsonify(error="請以 JSON 傳送設定。"), 415
            token = request.headers.get("X-CSRF-Token", "")
            with lock:
                issued = tokens.get(token)
            if issued is None or time.monotonic() - issued > 86400:
                return jsonify(error="控制台驗證已過期，請重新整理頁面。"), 403

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def page_token():
        token = secrets.token_urlsafe(32)
        with lock:
            if len(tokens) >= 256:
                del tokens[next(iter(tokens))]
            tokens[token] = time.monotonic()
        return token

    @app.get("/")
    def index():
        return render_template("monitor.html", csrf_token=page_token(), stations=STATIONS,
                               settings=MonitorConfig(destination='雲林', max_minutes=720).as_dict())

    @app.get("/booking")
    def booking():
        return render_template("index.html", csrf_token=page_token(), stations=STATIONS, settings=saved_config())

    @app.get("/api/status")
    def status():
        return jsonify(snapshot())

    def json_body():
        body = request.get_json()
        if not isinstance(body, dict):
            raise ValueError("設定必須是 JSON 物件。")
        return body

    @app.get("/api/monitor/status")
    def monitor_status():
        return jsonify(seat_monitor.snapshot())

    @app.post("/api/monitor/credentials")
    def monitor_credentials():
        try:
            body = json_body()
            if set(body) != {"client_id", "client_secret"}:
                raise ValueError
            if any(not isinstance(body[key], str) or not body[key].strip()
                   or len(body[key]) > 4096 for key in ("client_id", "client_secret")):
                raise ValueError
            seat_monitor.configure(body["client_id"].strip(), body["client_secret"].strip())
            return jsonify(seat_monitor.snapshot())
        except (BadRequest, RequestEntityTooLarge):
            raise
        except ValueError:
            return jsonify(error="請填寫有效的 TDX Client ID 與 Client Secret。"), 400
        except RuntimeError:
            return jsonify(error="目前無法變更金鑰，請先停止監控再試。"), 409
        except Exception:
            # Credentials must never enter error responses or exception logs.
            app.logger.error("Unable to configure TDX credentials")
            return jsonify(error="無法設定 TDX 金鑰，請稍後再試。"), 500

    @app.post("/api/monitor/start")
    def monitor_start():
        try:
            seat_monitor.start(MonitorConfig.from_dict(json_body()))
            return jsonify(seat_monitor.snapshot())
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post("/api/monitor/stop")
    def monitor_stop():
        try:
            if json_body():
                raise ValueError("停止監控不接受額外設定。")
            seat_monitor.stop()
            return jsonify(seat_monitor.snapshot())
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post("/api/start")
    def start():
        try:
            config = BookingConfig.from_dict(json_body())
            with lock:
                service.start(config)
                warning = None
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix(".tmp")
                    temporary.write_text(json.dumps(config.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
                    temporary.replace(path)
                except OSError:
                    app.logger.exception("Cannot save THSR preferences")
                    warning = "任務已啟動，但無法儲存本機設定。"
                result = snapshot()
                if warning:
                    result["warning"] = warning
                return jsonify(result)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post("/api/stop")
    def stop():
        try:
            json_body()
            service.stop()
            return jsonify(snapshot())
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post("/api/resume")
    def resume():
        try:
            json_body()
            service.resume()
            return jsonify(snapshot())
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.errorhandler(BadRequest)
    def bad_json(_error):
        return jsonify(error="JSON 格式不正確，請重新整理後再試。"), 400

    @app.errorhandler(RequestEntityTooLarge)
    def oversized(_error):
        return jsonify(error="設定資料過大。"), 413

    @app.errorhandler(500)
    def unexpected(_error):
        return jsonify(error="控制台發生錯誤，請查看本機 state/server-error.log。"), 500

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=5090, debug=False, use_reloader=False, threaded=True)
