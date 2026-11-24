"""HTTP adapters for the modular VieShow console.

The booking algorithm lives in vieshow_takeover_v3; this module owns no worker loop.
The original factory and endpoint names remain compatible with the CLI.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
from pathlib import Path
import subprocess as subprocess
import threading
import time as time

from flask import Flask, jsonify, render_template, request
from werkzeug.local import LocalProxy

from ticket_bot.config import AppConfig, load_config
from ticket_bot.notifications.discord import send_discord
from ticket_bot.platforms.vieshow_parser import THEATER_CODES
from ticket_bot.web import browser
from ticket_bot.web.browser import (
    _chrome_process_running as _chrome_process_running,
    _detect_chrome_executable as _detect_chrome_executable,
    _fetch_takeover_showtimes as _fetch_takeover_showtimes,
    _is_local_port_open as _is_local_port_open,
)
from ticket_bot.web.controller import RunConflict, RunController
from ticket_bot.web.jobs import JobRegistry
from ticket_bot.web.notifications import (
    NotificationService,
    _is_discord_webhook_url as _is_discord_webhook_url,
    _load_discord_webhook_url as _load_discord_webhook_url,
    _persist_discord_webhook_url as _persist_discord_webhook_url,
    redact,
)
from ticket_bot.web.runtime import (
    _apply_takeover_settings as _apply_takeover_settings,
    _extract_takeover_settings as _extract_takeover_settings,
    _parse_bool as _parse_bool,
    _parse_float as _parse_float,
    _parse_int,
    build_runtime_objects,
)
from ticket_bot.web.storage import CaseStore, SettingsStore
from ticket_bot.vieshow_takeover_v3.timing import KNOBS as TIMING_KNOBS


def _launch_handoff_browser(debug_port: int) -> tuple[bool, str]:
    # Compatibility injection points for existing callers/tests.
    return browser._launch_handoff_browser(
        debug_port, port_open=_is_local_port_open, detect=_detect_chrome_executable,
        process_running=_chrome_process_running,
    )


class VieShowApplication(Flask):
    @property
    def bot_state(self):
        return self.extensions["vieshow"].state

    @property
    def bot_thread(self):
        return self.extensions["vieshow"].thread

    @property
    def bot_instance(self):
        return self.extensions["vieshow"].bot

    @property
    def bot_loop(self):
        return self.extensions["vieshow"].loop


def create_app(config_path: str = "config.yaml", *, controller_factory=RunController) -> Flask:
    app = VieShowApplication(__name__, template_folder="templates", static_folder="static")
    path = Path(config_path).resolve()
    app.config["TICKET_BOT_CONFIG_PATH"] = str(path)
    app.config["TICKET_BOT_ENV_PATH"] = str(path.with_name(".env"))
    env_path = path.with_name(".env")
    notifications = NotificationService(
        env_path, _load_discord_webhook_url(env_path) or os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
        sender=lambda **kwargs: send_discord(**kwargs),
        persist=lambda value, destination: _persist_discord_webhook_url(value, destination),
    )
    controller = controller_factory(notifications, thread_factory=threading.Thread)
    settings = SettingsStore(path.with_name("vieshow.settings.local.json"))
    cases = CaseStore(path.with_name("vieshow.cases.local.json"))
    app.extensions.update(vieshow=controller, vieshow_settings=settings, vieshow_notifications=notifications)
    registry = JobRegistry(path.parent / "vieshow-jobs.local", controller, settings,
                           lambda: controller_factory(notifications, thread_factory=threading.Thread),
                           lambda port: _is_local_port_open(port))
    app.extensions["vieshow_jobs"] = registry
    current_job = LocalProxy(lambda: registry.get(request.args.get("job", "default")))
    controller = LocalProxy(lambda: current_job.controller)
    settings = LocalProxy(lambda: current_job.settings)

    def job_data(data):
        if current_job.id != "default":
            port = current_job.debug_port
            nested = data.get("takeover_config", {})
            if not isinstance(nested, dict):
                raise ValueError("接手設定必須是 JSON 物件")
            data = {**data, "debug_port": port, "attach_debug_port": port,
                    "cdp_url": f"http://127.0.0.1:{port}",
                    "takeover_config": {**nested, "debug_port": port, "cdp_url": f"http://127.0.0.1:{port}"}}
        return data

    def payload() -> dict:
        data = request.get_json(silent=True)
        if data is None and not request.data:
            return {}
        if not isinstance(data, dict):
            raise ValueError("請傳送 JSON 物件")
        return data

    def base_config() -> AppConfig:
        try:
            return load_config(app.config["TICKET_BOT_CONFIG_PATH"])
        except FileNotFoundError:
            return AppConfig()

    @app.errorhandler(ValueError)
    def invalid_request(exc):
        return jsonify(error=redact(exc)), 400

    @app.route("/")
    def index():
        registry.get(request.args.get("job", "default"))
        return render_template("index.html", theaters=THEATER_CODES, timing_knobs=TIMING_KNOBS)

    @app.route("/api/jobs", methods=["GET", "POST"])
    def jobs():
        if request.method == "POST":
            job = registry.create(str(payload().get("name", "")))
            return jsonify(id=job.id, name=job.name, debug_port=job.debug_port), 201
        return jsonify(jobs=registry.snapshots())

    @app.route("/api/jobs/<job_id>", methods=["PATCH", "DELETE"])
    def job_detail(job_id):
        try:
            if request.method == "DELETE":
                registry.remove(job_id)
                return jsonify(deleted=job_id)
            job = registry.rename(job_id, str(payload().get("name", "")))
            return jsonify(id=job.id, name=job.name, debug_port=job.debug_port)
        except OSError:
            return jsonify(error="無法儲存任務清單"), 500

    @app.get("/api/health")
    def health():
        return jsonify(status="ok", architecture="vieshow-modular", version=1)

    @app.get("/api/theaters")
    def theaters():
        return jsonify([{"code": code, "name": name} for code, name in THEATER_CODES.items()])

    @app.get("/api/status")
    def status():
        return jsonify(controller.snapshot())

    @app.route("/api/settings", methods=["GET", "PUT"])
    def preferences():
        try:
            if request.method == "PUT":
                data = payload()
                values = data.get("settings", data)
                if not isinstance(values, dict):
                    raise ValueError("設定必須是 JSON 物件")
                if current_job.id != "default":
                    values = {**values, "attach_debug_port": current_job.debug_port}
                with registry.lock:
                    registry.check_port(current_job, _parse_int(values.get("attach_debug_port", current_job.debug_port), current_job.debug_port))
                    return jsonify(settings=settings.save(values))
            values = settings.read()
            if current_job.id != "default":
                values["attach_debug_port"] = current_job.debug_port
            return jsonify(settings=values)
        except OSError:
            return jsonify(error="無法讀寫控制台設定"), 500

    @app.route("/api/cases", methods=["GET", "POST"])
    def saved_cases():
        try:
            if request.method == "POST":
                data = payload()
                if not browser.is_showtime_page_url(data.get("page_url")):
                    # Remember which movie page this case belongs to, so applying
                    # it can send Chrome straight back there.
                    page_filter = str(settings.read().get("attach_page_url_substring") or "vscinemas.com.tw").strip()
                    info = browser._current_booking_page(registry.browser_port(current_job), page_filter,
                                                         port_open=_is_local_port_open)
                    url = info.get("url") if browser.is_showtime_page_url(info.get("url")) else ""
                    if not url and browser.is_showtime_page_url(controller.snapshot().get("showtime_url")):
                        url = controller.snapshot()["showtime_url"]
                    data = {**data, "page_url": url,
                            "movie_title": info.get("movie_title", "") if url == info.get("url") else "",
                            "cinema_name": info.get("cinema_name", "") if url == info.get("url") else ""}
                    title = str(data.get("movie_title") or "")
                    if title and title not in str(data.get("name") or ""):
                        data["name"] = f"{title} · {data.get('name') or ''}".strip(" ·")
                return jsonify(case=cases.save(data)), 201
            return jsonify(cases=cases.list())
        except OSError:
            return jsonify(error="無法讀寫已存案件"), 500

    @app.delete("/api/cases/<case_id>")
    def delete_case(case_id):
        try:
            if not cases.delete(case_id):
                return jsonify(error="找不到這個案件"), 404
            return jsonify(deleted=case_id)
        except OSError:
            return jsonify(error="無法讀寫已存案件"), 500

    @app.post("/api/notifications/discord")
    def configure_discord():
        data = payload()
        try:
            sent = asyncio.run(notifications.configure(str(data.get("webhook_url", "")).strip()))
        except ValueError:
            raise
        except OSError:
            return jsonify(error="Discord 測試或設定儲存失敗，請確認連線與檔案權限"), 500
        except Exception as exc:
            controller.add_log(f"Discord webhook test failed: {exc}")
            return jsonify(error="Discord 測試失敗，請確認 Webhook 與連線"), 502
        if not sent:
            return jsonify(error="Discord rejected the webhook test"), 502
        controller.add_log("Discord monitoring configured; test notification sent.")
        return jsonify(status="configured", test_sent=True, persistent=True)

    @app.route("/api/notifications/discord/preferences", methods=["GET", "POST"])
    def discord_preferences():
        if request.method == "POST":
            return jsonify(notifications.save_preferences(payload()))
        return jsonify(notifications.preferences())

    @app.post("/api/launch-handoff-browser")
    def launch_browser():
        data = job_data(payload())
        port = _parse_int(data.get("debug_port", data.get("attach_debug_port", 9222)), 9222)
        if not 1 <= port <= 65535:
            raise ValueError("Chrome 連接埠必須介於 1 到 65535")
        if controller.snapshot()["running"]:
            return jsonify(error="任務執行中，請先停止再操作瀏覽器"), 409
        with registry.lock:
            registry.check_port(current_job, port)
            if current_job.id == "default":
                ok, message = _launch_handoff_browser(port)
            else:
                ok, message = browser._launch_handoff_browser(port, profile_id=current_job.id)
        if ok:
            return jsonify(status="ready" if _is_local_port_open(port) else "launched", message=message)
        return jsonify(error=redact(message)), 500

    @app.post("/api/focus-browser")
    def focus_browser():
        port = registry.browser_port(current_job)
        page_filter = str(settings.read().get("attach_page_url_substring") or "vscinemas.com.tw").strip()
        ok, message, info = browser._focus_handoff_browser(port, page_filter, port_open=_is_local_port_open)
        if not ok:
            return jsonify(error=redact(message), debug_port=port), 409
        return jsonify(status="focused", message=message, debug_port=port,
                       url=str(info.get("url", "")), title=str(info.get("title", "")))

    @app.post("/api/takeover/showtimes")
    def showtimes():
        data = job_data(payload())
        port = _parse_int(data.get("debug_port", data.get("attach_debug_port", 9222)), 9222)
        page_filter = str(data.get("page_url_substring") or data.get("attach_page_url_substring")
                          or data.get("page_filter") or "vscinemas.com.tw").strip()
        if controller.snapshot()["running"]:
            return jsonify(error="任務執行中，請先停止再重抓場次"), 409
        if not 1 <= port <= 65535 or not _is_local_port_open(port):
            return jsonify(error=f"Chrome debugging port {port} is not open"), 400
        registry.check_port(current_job, port)
        try:
            options = _fetch_takeover_showtimes(debug_port=port, page_url_substring=page_filter)
        except Exception as exc:
            controller.add_log(f"Failed to read showtimes: {exc}")
            return jsonify(error="無法讀取場次，請確認接手瀏覽器目前頁面"), 502
        return jsonify(debug_port=port, page_url_substring=page_filter, showtimes=options)

    @app.post("/api/start")
    def start():
        data = job_data(payload())
        cfg = base_config()
        spec = build_runtime_objects(data, cfg)
        if current_job.id != "default":
            if spec.mode != "takeover":
                raise ValueError("新增任務請使用獨立瀏覽器接手模式")
            spec.event.name = f"{current_job.name} · {spec.event.name}"
        port = spec.config.vieshow.takeover.debug_port
        if spec.mode == "takeover" and not _is_local_port_open(port):
            return jsonify(error=f"接手 Chrome 尚未就緒，請先開啟 127.0.0.1:{port} 的接手瀏覽器"), 400
        webhook = str(data.get("discord_webhook_url") or notifications.webhook
                      or cfg.notifications.discord.webhook_url or "").strip()
        job_controller = current_job.controller  # the callback runs outside this request
        run_settings = dict(data)

        def remember_ticket_page(url: str, info: dict) -> None:
            when = " ".join(part for part in (str(info.get("date") or ""), str(info.get("time") or "")) if part)
            case, created = cases.save_ticket_page({
                "ticket_url": url, "settings": run_settings, "showtime_text": when,
                "movie_title": info.get("movie", ""), "cinema_name": info.get("cinema", ""),
                "page_url": info.get("showtime_url", ""),
            })
            job_controller.add_log(f"已把票種頁存成案件：{case['name']}" if created
                                   else f"這個票種頁已經存過案件（{case['name']}），不重複新增。")

        spec = dataclasses.replace(spec, on_ticket_page=remember_ticket_page)
        try:
            with registry.lock:
                registry.check_port(current_job, port)
                if spec.mode == "takeover":
                    # Keep the connection bound to the checked, task-owned port.
                    endpoint = f"http://127.0.0.1:{port}"
                    spec.config.vieshow.takeover.cdp_url = endpoint
                    spec.config.browser.attach_cdp_url = endpoint
                    spec.config.vieshow.attach_cdp_url = endpoint
                run_id = controller.start(spec, webhook)
                current_job.debug_port = port
        except RunConflict as exc:
            return jsonify(error=str(exc)), 400
        except ValueError:
            raise
        except Exception:
            return jsonify(error="無法啟動任務，請查看日誌"), 500
        return jsonify(status="started", mode=spec.mode, run_id=run_id)

    @app.post("/api/navigate")
    def navigate_browser():
        url = str(payload().get("url") or "").strip()
        if not (browser.is_showtime_page_url(url) or browser.is_ticket_page_url(url)):
            raise ValueError("只能前往威秀的電影場次頁或票種頁")
        if controller.snapshot()["running"]:
            return jsonify(error="任務執行中，請先停止再切換場次頁"), 409
        port = registry.browser_port(current_job)
        page_filter = str(settings.read().get("attach_page_url_substring") or "vscinemas.com.tw").strip()
        ok, detail = browser._navigate_handoff_browser(port, url, page_filter, port_open=_is_local_port_open)
        if not ok:
            return jsonify(error=detail), 409
        return jsonify(status="navigated", url=detail)

    @app.post("/api/reset")
    def reset_run():
        data = payload()
        try:
            controller.reset()
        except RunConflict:
            return jsonify(error="任務執行中，請先停止再重置"), 409
        message, navigated = "已重置任務", ""
        if _parse_bool(data.get("return_to_showtimes"), True):
            port = registry.browser_port(current_job)
            url = str(controller.snapshot().get("showtime_url") or browser.VIESHOW_TICKET_HOME)
            page_filter = str(settings.read().get("attach_page_url_substring") or "vscinemas.com.tw").strip()
            ok, detail = browser._navigate_handoff_browser(port, url, page_filter, port_open=_is_local_port_open)
            if ok:
                message, navigated = "已重置，Chrome 回到場次頁了", detail
            else:
                message = f"已重置，但{detail}"
        return jsonify(status="reset", message=message, navigated=navigated)

    @app.post("/api/stop")
    def stop():
        if not controller.stop():
            return jsonify(error="Bot is not running"), 400
        return jsonify(status="stopping")

    return app
