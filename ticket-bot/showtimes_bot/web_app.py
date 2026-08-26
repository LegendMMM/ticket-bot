from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections import deque
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

from flask import Flask, jsonify, render_template, request


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ticket_bot.showtimes_takeover import ShowtimesTakeoverFlow, read_showtime_options  # noqa: E402
from ticket_bot.notifications.discord import send_discord  # noqa: E402
from showtimes_bot.runtime import (  # noqa: E402
    SHOWTIMES_TIMING_DEFAULTS,
    apply_overrides,
    as_bool,
    as_int,
    build_runtime_objects,
    load_yaml,
)

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://www.showtimes.com.tw/ticketing"
DEFAULT_DEBUG_PORT = 9333
_DISCORD_WEBHOOK_LOG_RE = re.compile(
    r"https://(?:discord(?:app)?\.com|canary\.discord\.com|ptb\.discord\.com)"
    r"/api/webhooks/[^\s\"'<>]+",
    re.IGNORECASE,
)


def _redact_discord_webhooks(value: str) -> str:
    return _DISCORD_WEBHOOK_LOG_RE.sub("<redacted-discord-webhook>", str(value or ""))


class _SecretRedactingFormatter(logging.Formatter):
    """Apply final-output redaction, including formatted exception text."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact_discord_webhooks(super().format(record))


def _configure_logging(log_path: Path) -> None:
    formatter = _SecretRedactingFormatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        logging.FileHandler(log_path, encoding="utf-8"),
    ]
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _normalize_showtime_options(payload) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for item in list(payload or []):
        if not isinstance(item, dict):
            continue
        raw_option_id = item.get("option_id")
        if raw_option_id is None:
            raw_option_id = item.get("optionId", "")
        text = str(item.get("text") or item.get("value") or "").strip()
        value = str(item.get("value") or item.get("text") or "").strip()
        if not text and not value:
            continue
        normalized.append(
            {
                "option_id": str(raw_option_id).strip(),
                "value": value,
                "text": text,
            }
        )
    return normalized


def _resolve_fresh_showtime(
    options: list[dict[str, str]],
    *,
    requested_option_id: str,
    requested_text: str,
) -> dict[str, str] | None:
    """Resolve a client selection against the current page without guessing."""
    option_id = requested_option_id.strip()
    text = requested_text.strip()

    exact = [
        item
        for item in options
        if item["option_id"] == option_id and item["text"] == text
    ]
    if len(exact) == 1:
        return exact[0]

    matching_text = [item for item in options if text and item["text"] == text]
    if len(matching_text) == 1:
        return matching_text[0]

    # A page with exactly one showtime is unambiguous even if an old Web tab
    # submitted a stale option index or time label.
    if len(options) == 1:
        return options[0]
    return None


def _is_discord_webhook_url(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized.startswith(
        (
            "https://discord.com/api/webhooks/",
            "https://discordapp.com/api/webhooks/",
            "https://canary.discord.com/api/webhooks/",
            "https://ptb.discord.com/api/webhooks/",
        )
    )


def _persist_discord_webhook_url(webhook_url: str, env_path: Path) -> None:
    """Save the webhook without ever returning or logging its value."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    replacement = f"DISCORD_WEBHOOK_URL={webhook_url}"
    updated: list[str] = []
    replaced = False
    for line in lines:
        if line.strip().startswith("DISCORD_WEBHOOK_URL="):
            if not replaced:
                updated.append(replacement)
                replaced = True
            continue
        updated.append(line)
    if not replaced:
        updated.append(replacement)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def _load_discord_webhook_url(env_path: Path) -> str:
    if not env_path.exists():
        return ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "DISCORD_WEBHOOK_URL":
            return value.strip().strip('"').strip("'")
    return ""


def _is_local_port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _detect_chrome_executable() -> str:
    candidates = [
        os.getenv("BROWSER_EXECUTABLE_PATH", ""),
        os.getenv("CHROME_EXECUTABLE_PATH", ""),
        os.path.join(os.getenv("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.getenv("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.getenv("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.getenv("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.getenv("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.getenv("LOCALAPPDATA", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        shutil.which("chrome") or "",
        shutil.which("msedge") or "",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return ""


def _debug_user_data_dir(executable_path: str) -> Path:
    local_appdata = Path(os.getenv("LOCALAPPDATA", str(Path.home())))
    exe_lower = executable_path.lower()
    if "msedge" in exe_lower:
        return local_appdata / "ticket-bot" / "showtimes-edge-debug-profile"
    return local_appdata / "ticket-bot" / "showtimes-chrome-debug-profile"


def _launch_handoff_browser(debug_port: int) -> tuple[bool, str]:
    if _is_local_port_open(debug_port):
        return True, f"Chrome debugging port is ready: 127.0.0.1:{debug_port}"

    executable = _detect_chrome_executable()
    if not executable:
        return False, "Cannot find Chrome/Edge executable."

    user_data_dir = _debug_user_data_dir(executable)
    user_data_dir.mkdir(parents=True, exist_ok=True)

    command = [
        executable,
        f"--remote-debugging-port={debug_port}",
        f"--user-data-dir={user_data_dir}",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        DEFAULT_URL,
    ]

    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        logger.exception("Failed to launch browser")
        return False, f"Failed to launch browser: {exc}"

    deadline = time.time() + 12.0
    while time.time() < deadline:
        if _is_local_port_open(debug_port):
            return True, (
                "Browser launched. Please finish login/captcha manually and navigate to the desired "
                "ShowTimes ticketing flow tab."
            )
        time.sleep(0.25)

    return False, f"Browser launched but debugging port 127.0.0.1:{debug_port} is still not reachable."


def create_app(config_path: str = "showtimes_bot/config.yaml") -> Flask:
    template_dir = Path(__file__).resolve().parent / "templates"
    app = Flask(__name__, template_folder=str(template_dir))
    app.config["SHOWTIMES_CONFIG_PATH"] = config_path
    app.config["SHOWTIMES_ENV_PATH"] = str(Path(config_path).with_name(".env"))
    persisted_webhook = _load_discord_webhook_url(Path(app.config["SHOWTIMES_ENV_PATH"]))
    app.bot_state = {
        "running": False,
        "mode": "idle",
        "status": "idle",
        "logs": deque(maxlen=300),
        "discord_webhook_url": persisted_webhook,
        "discord_test_status": "not_tested",
        "discord_notification_status": "not_sent",
        "discord_notification_sent": False,
    }
    app.bot_thread: threading.Thread | None = None
    app.bot_instance = None
    notification_lock = threading.RLock()

    def _add_log(message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        app.bot_state["logs"].append(
            f"[{timestamp}] {_redact_discord_webhooks(message)}"
        )

    def _status_callback(message: str) -> None:
        _add_log(message)

    def _send_flow_discord_notification(
        *,
        event_name: str,
        event_url: str,
        status: str,
        notification_kind: str,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        with notification_lock:
            if app.bot_state["status"] == "stopped":
                if app.bot_state["discord_notification_status"] == "pending":
                    app.bot_state["discord_notification_status"] = "not_sent"
                return
            if app.bot_state["discord_notification_sent"]:
                return

            active_webhook = str(app.bot_state["discord_webhook_url"] or "").strip()
            if not active_webhook:
                app.bot_state["discord_notification_status"] = "not_configured"
                _add_log(f"Discord {notification_kind} notification not configured.")
                return

            try:
                delivery = send_discord(
                    webhook_url=active_webhook,
                    event_name=event_name,
                    url=event_url,
                    status=status,
                    platform="showtimes",
                )
                notified = (
                    loop.run_until_complete(delivery)
                    if loop is not None
                    else asyncio.run(delivery)
                )
                app.bot_state["discord_notification_sent"] = bool(notified)
                app.bot_state["discord_notification_status"] = (
                    "sent" if notified else "rejected"
                )
                _add_log(
                    f"Discord {notification_kind} notification sent."
                    if notified
                    else f"Discord {notification_kind} notification was rejected."
                )
            except Exception as notify_exc:
                app.bot_state["discord_notification_status"] = "failed"
                _add_log(
                    f"Discord {notification_kind} notification failed "
                    f"({type(notify_exc).__name__})."
                )
                logger.warning(
                    "Discord %s notification failed (%s)",
                    notification_kind,
                    type(notify_exc).__name__,
                )

    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/api/status")
    def api_status():
        return jsonify(
            {
                "running": app.bot_state["running"],
                "mode": app.bot_state["mode"],
                "status": app.bot_state["status"],
                "logs": list(app.bot_state["logs"]),
                "discord_configured": bool(app.bot_state["discord_webhook_url"]),
                "discord_test_status": app.bot_state["discord_test_status"],
                "discord_notification_status": app.bot_state["discord_notification_status"],
                "discord_notification_sent": app.bot_state["discord_notification_sent"],
            }
        )

    @app.route("/api/notifications/discord", methods=["POST"])
    def api_configure_discord():
        data = request.get_json(silent=True) or {}
        webhook_url = str(data.get("webhook_url", "")).strip()
        if not _is_discord_webhook_url(webhook_url):
            app.bot_state["discord_test_status"] = "invalid"
            return jsonify({"error": "Please enter a valid Discord webhook URL"}), 400

        try:
            sent = asyncio.run(
                send_discord(
                    webhook_url=webhook_url,
                    event_name="ShowTimes seat monitor",
                    url="http://127.0.0.1:5050",
                    status="Discord monitoring is ready",
                    platform="showtimes",
                )
            )
        except Exception as exc:
            app.bot_state["discord_test_status"] = "failed"
            logger.warning("Discord webhook test failed (%s)", type(exc).__name__)
            return jsonify({"error": "Discord test failed"}), 502

        if not sent:
            app.bot_state["discord_test_status"] = "rejected"
            return jsonify({"error": "Discord rejected the webhook test"}), 502

        try:
            _persist_discord_webhook_url(
                webhook_url,
                Path(app.config["SHOWTIMES_ENV_PATH"]),
            )
        except OSError as exc:
            app.bot_state["discord_test_status"] = "save_failed"
            logger.warning("Discord webhook persistence failed (%s)", type(exc).__name__)
            return jsonify({"error": "Discord test passed but saving failed"}), 500

        # Update the shared state after persistence so a running worker picks up
        # the latest successfully tested URL before its terminal notification.
        app.bot_state["discord_webhook_url"] = webhook_url
        app.bot_state["discord_test_status"] = "sent"
        _add_log("Discord monitoring configured; test notification sent.")
        return jsonify({"status": "configured", "test_sent": True, "persistent": True})

    @app.route("/api/launch-handoff-browser", methods=["POST"])
    def api_launch_handoff_browser():
        data = request.get_json(silent=True) or {}
        debug_port = as_int(
            data.get("debug_port", data.get("attach_debug_port", DEFAULT_DEBUG_PORT)),
            DEFAULT_DEBUG_PORT,
        )
        ok, message = _launch_handoff_browser(debug_port)
        if ok:
            return jsonify({"status": "ready" if _is_local_port_open(debug_port) else "launched", "message": message})
        return jsonify({"error": message}), 500

    @app.route("/api/takeover/showtimes", methods=["POST"])
    def api_takeover_showtimes():
        data = request.get_json(silent=True) or {}
        debug_port = as_int(
            data.get("debug_port", data.get("attach_debug_port", DEFAULT_DEBUG_PORT)),
            DEFAULT_DEBUG_PORT,
        )
        page_url_substring = str(data.get("page_url_substring") or "showtimes.com.tw/ticketing").strip() or "showtimes.com.tw/ticketing"
        if not _is_local_port_open(debug_port):
            return jsonify({"error": f"Chrome debugging port {debug_port} is not open"}), 400
        try:
            payload = asyncio.run(
                read_showtime_options(
                    cdp_url=f"http://127.0.0.1:{debug_port}",
                    page_url_substring=page_url_substring,
                )
            )
        except Exception as exc:
            logger.exception("Failed to load showtimes")
            return jsonify({"error": f"Failed to read showtimes: {exc}"}), 500
        normalized = _normalize_showtime_options(payload)
        return jsonify(
            {
                "debug_port": debug_port,
                "page_url_substring": page_url_substring,
                "showtimes": normalized,
            }
        )

    @app.route("/api/start", methods=["POST"])
    def api_start():
        if app.bot_state["running"]:
            return jsonify({"error": "Bot is already running"}), 400

        request_payload = request.get_json(silent=True)
        data = request_payload if isinstance(request_payload, dict) else {}
        requested_event_name = str(data.get("event_name") or "ShowTimes Takeover").strip()
        app.bot_state["logs"].clear()
        app.bot_state["mode"] = "takeover"
        app.bot_state["discord_notification_status"] = "pending"
        app.bot_state["discord_notification_sent"] = False
        if request_payload is not None and not isinstance(request_payload, dict):
            app.bot_state["status"] = "error"
            _add_log("[error] Start payload must be a JSON object.")
            _send_flow_discord_notification(
                event_name=requested_event_name,
                event_url=DEFAULT_URL,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": "Start payload must be a JSON object."}), 400

        config_file = Path(app.config["SHOWTIMES_CONFIG_PATH"])
        try:
            raw = load_yaml(config_file)
        except Exception as exc:
            app.bot_state["status"] = "error"
            _add_log(f"[error] Config load failed ({type(exc).__name__}).")
            _send_flow_discord_notification(
                event_name=requested_event_name,
                event_url=DEFAULT_URL,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": f"Config load failed: {exc}"}), 400

        try:
            cfg, event, session = build_runtime_objects(raw)
            debug_port = as_int(
                data.get(
                    "debug_port",
                    data.get("attach_debug_port", cfg.showtimes.takeover.debug_port),
                ),
                cfg.showtimes.takeover.debug_port,
            )
            page_url_substring = (
                str(
                    data.get(
                        "page_url_substring",
                        cfg.showtimes.takeover.page_url_substring,
                    )
                ).strip()
                or cfg.showtimes.takeover.page_url_substring
            )
            event_name = str(data.get("event_name") or event.name).strip() or event.name
            showtime_keyword = str(
                data.get("showtime_keyword")
                or data.get("selected_showtime_value")
                or cfg.showtimes.showtime_keyword
            ).strip()
            selected_option_id = str(
                data.get("selected_showtime_option_id") or event.presale_code
            ).strip()
            ticket_type = (
                str(data.get("ticket_type") or cfg.showtimes.ticket_type).strip()
                or cfg.showtimes.ticket_type
            )
            ticket_count = as_int(
                data.get("ticket_count", event.ticket_count),
                event.ticket_count,
            )
            manual_seat_selection = as_bool(
                data.get(
                    "manual_seat_selection",
                    cfg.showtimes.manual_seat_selection,
                ),
                cfg.showtimes.manual_seat_selection,
            )
            skip_concessions = as_bool(
                data.get("skip_concessions", cfg.showtimes.skip_concessions),
                cfg.showtimes.skip_concessions,
            )
            sale_time = str(data.get("sale_time") or event.sale_time).strip()
            timing_overrides = {
                key: data[key]
                for key in SHOWTIMES_TIMING_DEFAULTS
                if key in data
            }
            apply_overrides(
                cfg,
                event,
                debug_port=debug_port,
                page_url_substring=page_url_substring,
                showtime_keyword=showtime_keyword,
                ticket_count=ticket_count,
                ticket_type=ticket_type,
                manual_seat_selection=manual_seat_selection,
                skip_concessions=skip_concessions,
                sale_time=sale_time,
                presale_code=selected_option_id,
                timing_overrides=timing_overrides,
            )
            event.name = event_name
        except Exception as exc:
            app.bot_state["status"] = "error"
            _add_log(f"[error] Runtime setup failed ({type(exc).__name__}).")
            _send_flow_discord_notification(
                event_name=requested_event_name,
                event_url=DEFAULT_URL,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": f"Runtime setup failed: {exc}"}), 400

        try:
            port_is_open = _is_local_port_open(cfg.showtimes.takeover.debug_port)
        except Exception as exc:
            app.bot_state["status"] = "error"
            _add_log(f"[error] Chrome port check failed ({type(exc).__name__}).")
            _send_flow_discord_notification(
                event_name=event.name,
                event_url=event.url,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": f"Chrome port check failed: {exc}"}), 500

        if not port_is_open:
            app.bot_state["status"] = "error"
            _add_log(
                f"[error] Chrome debugging port {cfg.showtimes.takeover.debug_port} is not open."
            )
            _send_flow_discord_notification(
                event_name=event.name,
                event_url=event.url,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify(
                {"error": f"Chrome debugging port {cfg.showtimes.takeover.debug_port} is not open."}
            ), 400

        try:
            current_payload = asyncio.run(
                read_showtime_options(
                    cdp_url=cfg.showtimes.takeover.resolved_cdp_url(),
                    page_url_substring=cfg.showtimes.takeover.page_url_substring,
                )
            )
        except Exception as exc:
            logger.exception("Failed to validate the current showtime before start")
            app.bot_state["status"] = "error"
            _add_log(
                f"[error] Failed to validate the current showtime ({type(exc).__name__})."
            )
            _send_flow_discord_notification(
                event_name=event.name,
                event_url=event.url,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": f"無法重新讀取目前秀泰場次，請稍後再試：{exc}"}), 502

        try:
            current_showtimes = _normalize_showtime_options(current_payload)
            fresh_showtime = None
            if current_showtimes:
                fresh_showtime = _resolve_fresh_showtime(
                    current_showtimes,
                    requested_option_id=selected_option_id,
                    requested_text=showtime_keyword,
                )
                if fresh_showtime is None:
                    app.bot_state["status"] = "error"
                    _add_log("[error] The selected showtime changed before takeover started.")
                    _send_flow_discord_notification(
                        event_name=event.name,
                        event_url=event.url,
                        status="搶票失敗",
                        notification_kind="failure",
                    )
                    return jsonify(
                        {"error": "目前頁面的場次已變更，請重新整理並重選場次。"}
                    ), 409
                showtime_keyword = fresh_showtime["text"]
                selected_option_id = fresh_showtime["option_id"]
                apply_overrides(
                    cfg,
                    event,
                    showtime_keyword=showtime_keyword,
                    presale_code=selected_option_id,
                )
        except Exception as exc:
            app.bot_state["status"] = "error"
            _add_log(f"[error] Showtime validation failed ({type(exc).__name__}).")
            _send_flow_discord_notification(
                event_name=event.name,
                event_url=event.url,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": f"Showtime validation failed: {exc}"}), 502

        app.bot_state["running"] = True
        app.bot_state["status"] = "running"
        _add_log(f"Event: {event.name}")
        _add_log(f"Showtime keyword: {cfg.showtimes.showtime_keyword or '(none)'}")
        if fresh_showtime is not None:
            _add_log(
                "Fresh page showtime: "
                f"option {fresh_showtime['option_id']} / {fresh_showtime['text']}"
            )
        _add_log(f"Ticket type/count: {cfg.showtimes.ticket_type} x {event.ticket_count}")
        _add_log(f"Manual seat selection: {cfg.showtimes.manual_seat_selection}")
        _add_log(f"Skip concessions: {cfg.showtimes.skip_concessions}")
        _add_log(
            "Timing seconds: "
            f"presale={cfg.showtimes.presale_far_retry_seconds:g}/"
            f"{cfg.showtimes.presale_near_retry_seconds:g}/"
            f"{cfg.showtimes.presale_rush_retry_seconds:g}, "
            f"no-seat={cfg.showtimes.seat_release_retry_seconds:g}, "
            f"seat-refresh={cfg.showtimes.seat_stale_refresh_seconds:g}, "
            f"event-restore={cfg.showtimes.event_restore_retry_seconds:g}, "
            f"ticket-scan={cfg.showtimes.ticket_status_scan_seconds:g}, "
            f"ticket-submit={cfg.showtimes.ticket_next_retry_seconds:g}, "
            f"concessions={cfg.showtimes.concessions_next_retry_seconds:g}, "
            f"cdp-recovery={cfg.showtimes.cdp_recovery_delay_seconds:g}"
        )
        _add_log(f"Attach CDP: {cfg.showtimes.takeover.resolved_cdp_url()}")
        _add_log(f"Page filter: {cfg.showtimes.takeover.page_url_substring}")

        def _run_bot() -> None:
            loop = asyncio.new_event_loop()
            bot = None
            try:
                asyncio.set_event_loop(loop)
                bot = ShowtimesTakeoverFlow(cfg, event, session=session)
                bot.set_status_callback(_status_callback)
                with notification_lock:
                    if app.bot_state["status"] == "stopped":
                        return
                    app.bot_instance = bot
                success = loop.run_until_complete(bot.run())
                with notification_lock:
                    if app.bot_state["status"] != "stopped":
                        app.bot_state["status"] = "success" if success else "error"
                        _add_log(
                            "Reached confirm order page. Continue manually; "
                            "no payment control was clicked."
                            if success
                            else "Finished before reaching confirm order page."
                        )
                        _send_flow_discord_notification(
                            event_name=event.name,
                            event_url=event.url,
                            status="搶票成功" if success else "搶票失敗",
                            notification_kind="success" if success else "failure",
                            loop=loop,
                        )
            except Exception as exc:
                with notification_lock:
                    if app.bot_state["status"] != "stopped":
                        app.bot_state["status"] = "error"
                        _send_flow_discord_notification(
                            event_name=event.name,
                            event_url=event.url,
                            status="搶票失敗",
                            notification_kind="failure",
                            loop=loop,
                        )
                _add_log(f"[error] {type(exc).__name__}: {exc}")
                logger.exception("ShowTimes web worker failed")
            finally:
                with notification_lock:
                    app.bot_state["running"] = False
                    app.bot_instance = None
                if bot is not None:
                    try:
                        loop.run_until_complete(bot.close())
                    except Exception:
                        logger.exception("ShowTimes bot cleanup failed")
                if not loop.is_closed():
                    loop.close()

        try:
            app.bot_thread = threading.Thread(target=_run_bot, daemon=True)
            app.bot_thread.start()
        except Exception as exc:
            app.bot_thread = None
            app.bot_state["running"] = False
            app.bot_state["status"] = "error"
            _add_log(f"[error] Failed to start worker ({type(exc).__name__}).")
            _send_flow_discord_notification(
                event_name=event.name,
                event_url=event.url,
                status="搶票失敗",
                notification_kind="failure",
            )
            return jsonify({"error": f"Failed to start worker: {exc}"}), 500
        return jsonify({"status": "started", "mode": "takeover"})

    @app.route("/api/stop", methods=["POST"])
    def api_stop():
        with notification_lock:
            if (
                not app.bot_state["running"]
                or app.bot_state["status"] != "running"
            ):
                return jsonify({"error": "Bot is not running"}), 400
            app.bot_state["status"] = "stopped"
            if app.bot_state["discord_notification_status"] == "pending":
                app.bot_state["discord_notification_status"] = "not_sent"
            _add_log("Stop requested.")
            bot_instance = app.bot_instance
        if bot_instance:
            try:
                bot_instance.request_stop()
            except Exception:
                logger.exception("Failed to request stop")
        return jsonify({"status": "stopping"})

    return app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ShowTimes standalone web UI")
    parser.add_argument("--config", default="showtimes_bot/config.yaml", help="Path to showtimes config")
    parser.add_argument("--host", default="127.0.0.1", help="Web host")
    parser.add_argument("--port", type=int, default=5050, help="Web port")
    return parser


def main() -> int:
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    _configure_logging(log_dir / "showtimes_web.log")
    args = _build_parser().parse_args()
    app = create_app(args.config)
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
