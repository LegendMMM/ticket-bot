from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from collections import deque
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse
from uuid import uuid4

from flask import Flask, Response, jsonify, render_template, request
import httpx


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ticket_bot.showtimes_takeover import ShowtimesTakeoverFlow, read_showtime_options  # noqa: E402
from ticket_bot.notifications.discord import send_discord  # noqa: E402
from ticket_bot.web.browser import _app_data_dir, _detect_chrome_executable, lean_chrome_args  # noqa: E402, F401
from ticket_bot.showtimes_takeover.coordination import SeatCoordinator  # noqa: E402
from ticket_bot.showtimes_takeover.flow import (  # noqa: E402
    _select_events_identity,
    _validated_select_events_url,
    read_event_page_info,
)
from showtimes_bot.cases import store_for as _case_store_for  # noqa: E402
from showtimes_bot.multi_jobs import MultiJobManager  # noqa: E402
from showtimes_bot.runtime import (  # noqa: E402
    SHOWTIMES_TIMING_DEFAULTS,
    apply_overrides,
    as_bool,
    as_int,
    build_runtime_objects,
    ensure_config,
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


def _load_env_value(env_path: Path, requested_key: str) -> str:
    if not env_path.exists():
        return ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == requested_key:
            return value.strip().strip('"').strip("'")
    return ""


def _load_discord_webhook_url(env_path: Path) -> str:
    return _load_env_value(env_path, "DISCORD_WEBHOOK_URL")


def _load_discord_mention_user_id(env_path: Path) -> str:
    value = _load_env_value(env_path, "DISCORD_MENTION_USER_ID")
    return value if value.isdigit() else ""


def _is_local_port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _debug_user_data_dir(executable_path: str, debug_port: int = DEFAULT_DEBUG_PORT) -> Path:
    # Only the file name decides: "msedge.exe" / "Microsoft Edge", never a folder name such as "Edgar".
    name = re.split(r"[\\/]", executable_path)[-1].lower()
    browser = "edge" if "edge" in name else "chrome"
    suffix = "" if debug_port == DEFAULT_DEBUG_PORT else f"-{debug_port}"
    return _app_data_dir() / "ticket-bot" / f"showtimes-{browser}-debug-profile{suffix}"


def _launch_handoff_browser(debug_port: int, *, require_new: bool = False) -> tuple[bool, str]:
    if _is_local_port_open(debug_port):
        if require_new:
            return False, "連接埠已被其他程式使用，請新增另一個多開任務。"
        return True, f"Chrome debugging port is ready: 127.0.0.1:{debug_port}"

    executable = _detect_chrome_executable()
    if not executable:
        return False, "Cannot find Chrome/Edge executable."

    user_data_dir = _debug_user_data_dir(executable, debug_port)
    user_data_dir.mkdir(parents=True, exist_ok=True)

    command = [
        executable,
        f"--remote-debugging-port={debug_port}",
        f"--user-data-dir={user_data_dir}",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        *lean_chrome_args(),
        DEFAULT_URL,
    ]

    try:
        # Keep the logged-in ShowTimes Chrome alive if the console is stopped
        # with Ctrl+C; otherwise the POSIX process group takes the browser down.
        subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
        )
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


def _discover_managed_target(debug_port: int, page_filter: str) -> str:
    """Read CDP discovery only; never guess which of several ticket tabs to use."""
    with httpx.Client(timeout=3.0, trust_env=False) as client:
        response = client.get(f"http://127.0.0.1:{debug_port}/json/list")
        response.raise_for_status()
        targets = response.json()
    matches = []
    for target in targets if isinstance(targets, list) else []:
        url = str(target.get("url") or "")
        parsed = urlparse(url)
        if (
            target.get("type") == "page"
            and parsed.hostname in {"showtimes.com.tw", "www.showtimes.com.tw"}
            and parsed.path.startswith("/ticketing")
            and page_filter in url
        ):
            matches.append(target)
    if len(matches) != 1:
        raise ValueError(
            "此任務的 Chrome 必須只保留一個符合設定的秀泰訂票分頁；"
            f"目前找到 {len(matches)} 個，請先開啟目標場次或關閉多餘分頁。"
        )
    websocket = str(matches[0].get("webSocketDebuggerUrl") or "")
    parsed = urlparse(websocket)
    if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port != debug_port:
        raise ValueError("無法確認這個秀泰分頁的 Chrome 連線。")
    return websocket


def _current_event_page(debug_port: int, page_filter: str) -> dict[str, str]:
    """The task's ShowTimes tab, when exactly one sits on a showtime (event) page."""
    with httpx.Client(timeout=3.0, trust_env=False) as client:
        response = client.get(f"http://127.0.0.1:{debug_port}/json/list")
        response.raise_for_status()
        targets = response.json()
    pages = []
    for target in targets if isinstance(targets, list) else []:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        url = _validated_select_events_url(target.get("url"))
        if url and page_filter in url:
            pages.append((url, str(target.get("title") or "")))
    if len(pages) != 1:
        return {"url": "", "title": ""}
    url, title = pages[0]
    title = re.sub(r"\s*[|｜\-–—]\s*秀泰.*$", "", title).strip()
    return {"url": url, "title": "" if "秀泰" in title or title.lower().startswith("showtimes") else title[:120]}


def _event_page_info(debug_port: int, page_filter: str, target: str = "") -> dict[str, str]:
    """電影名稱與影城（場次頁上的標題）；讀不到就回空字串，不影響存場次。"""
    try:
        return asyncio.run(read_event_page_info(
            cdp_url=target or f"http://127.0.0.1:{debug_port}",
            page_url_substring=page_filter,
        ))
    except Exception:  # noqa: BLE001 - 名稱只是輔助資訊
        return {"movie": "", "venue": ""}


async def _navigate_target(cdp_url: str, page_filter: str, url: str) -> None:
    from ticket_bot.browser.cdp_takeover import CDPTakeoverEngine

    cdp = CDPTakeoverEngine(command_timeout=5.0)
    await cdp.connect(cdp_url=cdp_url, page_url_substring=page_filter)
    try:
        await cdp._send("Page.navigate", {"url": url})  # noqa: SLF001
    finally:
        await cdp.close()


def _command_line_owns_port(line: str, profile: str, debug_port: int) -> bool:
    port_flag = rf'(?:^|\s)"?--remote-debugging-port={debug_port}(?=["\s]|$)'
    profile_flag = rf'(?:^|\s)"?--user-data-dir="?{re.escape(profile)}(?=["\s]|$)'
    return bool(re.search(port_flag, line) and re.search(profile_flag, line))


def _posix_listener_command_lines(debug_port: int) -> list[str]:
    """Command lines of the processes listening on the port (macOS / Linux)."""
    listeners = subprocess.run(
        ["lsof", "-nP", f"-iTCP:{debug_port}", "-sTCP:LISTEN", "-t"],
        capture_output=True, text=True, timeout=8, check=False,
    )
    lines = []
    for pid in listeners.stdout.split():
        if pid.isdigit():
            shown = subprocess.run(["ps", "-ww", "-o", "command=", "-p", pid],
                                   capture_output=True, text=True, timeout=8, check=False)
            lines.append(shown.stdout.strip())
    return lines


def _managed_browser_owns_port(debug_port: int) -> bool:
    """Verify restored Chrome instances by their dedicated port AND profile."""
    try:
        if os.name != "nt":
            profiles = [str(_debug_user_data_dir(name, debug_port)) for name in ("chrome", "msedge")]
            return any(
                _command_line_owns_port(line, profile, debug_port)
                for line in _posix_listener_command_lines(debug_port)
                for profile in profiles
            )
        command = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process -Filter "
            "\"Name = 'chrome.exe' OR Name = 'msedge.exe'\" | "
            "Select-Object Name,CommandLine | ConvertTo-Json -Compress"
        )
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, encoding="utf-8", timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW, check=True,
        )
        processes = json.loads(result.stdout or "[]")
        if isinstance(processes, dict):
            processes = [processes]
        for process in processes:
            line = str(process.get("CommandLine") or "").replace("/", "\\").lower()
            expected = str(_debug_user_data_dir(str(process.get("Name") or ""), debug_port)).replace("/", "\\").lower()
            if _command_line_owns_port(line, expected, debug_port):
                return True
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return False
    return False


def _read_managed_target_url(debug_port: int, websocket_url: str) -> str | None:
    """Read the exact target's URL without connecting to or operating its page."""
    parsed_ws = urlparse(websocket_url)
    if (
        parsed_ws.scheme != "ws" or parsed_ws.hostname not in {"127.0.0.1", "localhost"}
        or parsed_ws.port != debug_port
    ):
        raise ValueError("Invalid managed target")
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        response = client.get(f"http://127.0.0.1:{debug_port}/json/list")
        response.raise_for_status()
        targets = response.json()
    if not isinstance(targets, list):
        raise ValueError("Malformed Chrome target list")
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError("Malformed Chrome target")
        if target.get("webSocketDebuggerUrl") == websocket_url:
            url = target.get("url")
            if not isinstance(url, str) or not url:
                raise ValueError("Chrome target URL is not ready")
            return url
    return None  # Discovery succeeded and the original tab has been closed.


def _cleanup_idle_seat_reservations(manager: MultiJobManager) -> None:
    """Retire idle claims only after positively observing an abandoned cart."""
    with manager.lock:
        candidates = [
            (job_id, app, app.config.get("SHOWTIMES_LAST_TARGET_WEBSOCKET"))
            for job_id, app in manager.apps.items()
            if not app.bot_state["running"] and not app.start_lock.locked()
            and not app.browser_launch_lock.locked()
            and manager.coordinator.count_for_job(job_id)
            and app.config.get("SHOWTIMES_LAST_TARGET_WEBSOCKET")
        ]
    for job_id, app, websocket in candidates:
        try:
            url = _read_managed_target_url(app.config["SHOWTIMES_DEBUG_PORT"], websocket)
            parsed = urlparse(url or "")
            abandoned = url is None or (
                parsed.hostname in {"showtimes.com.tw", "www.showtimes.com.tw"}
                and re.fullmatch(
                    r"/ticketing/?|/ticketing/selectEvents/[^?#]+|/ticketing/cart/selectTicketTypes/\d+/?",
                    parsed.path, re.I,
                ) is not None
            )
        except (httpx.HTTPError, OSError, ValueError, TypeError):
            continue  # A transient disconnect is not proof that seats were released.
        if not abandoned:
            continue
        with manager.lock:
            if (
                manager.apps.get(job_id) is not app or app.bot_state["running"]
                or app.start_lock.locked()
                or app.browser_launch_lock.locked()
                or app.config.get("SHOWTIMES_LAST_TARGET_WEBSOCKET") != websocket
            ):
                continue
            result = manager.coordinator.clear_job(job_id)
        if result["cleared_count"]:
            app.log_local_notice(
                f"已離開原訂票流程，自動清除 {result['cleared_count']} 席本機避讓。"
            )


def create_app(
    config_path: str = "showtimes_bot/config.yaml",
    *,
    _manager: MultiJobManager | None = None,
    _job_id: str = "default",
    _job_name: str = "預設任務",
    _debug_port: int = DEFAULT_DEBUG_PORT,
    _seat_coordinator=None,
) -> Flask:
    template_dir = Path(__file__).resolve().parent / "templates"
    app = Flask(__name__, template_folder=str(template_dir))
    config_path = str(ensure_config(config_path))
    app.config["SHOWTIMES_CONFIG_PATH"] = config_path
    app.config["SHOWTIMES_ENV_PATH"] = str(Path(config_path).with_name(".env"))
    app.config["SHOWTIMES_JOB_ID"] = _job_id
    app.config["SHOWTIMES_JOB_NAME"] = _job_name
    app.config["SHOWTIMES_DEBUG_PORT"] = _debug_port
    app.config["SHOWTIMES_JOB_DELETED"] = False
    is_root = _manager is None
    manager = _manager or MultiJobManager(
        _seat_coordinator or SeatCoordinator(),
        Path(config_path).resolve().parent / "data" / "multi_jobs.json",
    )
    app.job_manager = manager
    app.start_lock = threading.Lock()
    app.browser_launch_lock = threading.Lock()
    env_path = Path(app.config["SHOWTIMES_ENV_PATH"])
    persisted_webhook = _load_discord_webhook_url(env_path)
    persisted_mention_user_id = _load_discord_mention_user_id(env_path)
    app.bot_state = {
        "running": False,
        "mode": "idle",
        "status": "idle",
        "logs": deque(maxlen=300),
        "discord_webhook_url": persisted_webhook,
        "discord_enabled": as_bool(_load_env_value(env_path, "DISCORD_ENABLED"), True),
        "booking_details": "",
        "discord_mention_user_id": persisted_mention_user_id,
        "discord_test_status": "not_tested",
        "discord_notification_status": "not_sent",
        "discord_notification_sent": False,
    }
    app.bot_thread: threading.Thread | None = None
    app.bot_instance = None
    # A slow Discord delivery may serialize this job's terminal transition, but
    # must never block another job's stop or event-loop callbacks.
    notification_lock = threading.RLock()
    if not is_root:
        root_app = manager.get("default")
        if root_app is not None:
            for key in ("discord_webhook_url", "discord_enabled", "discord_mention_user_id"):
                app.bot_state[key] = root_app.bot_state[key]
    manager.register(app)

    def _resolve_debug_port(data: dict, fallback: int = _debug_port) -> int:
        port = as_int(data.get("debug_port", data.get("attach_debug_port", fallback)), fallback)
        with manager.lock:
            manager.validate_port(_job_id, port)
            app.config["SHOWTIMES_DEBUG_PORT"] = port
        return port

    def _managed_target(port: int, page_filter: str) -> str:
        with manager.lock:
            needs_pinning = not is_root or len(manager.apps) > 1
        if not needs_pinning:
            return ""
        if not is_root and not _managed_browser_owns_port(port):
            raise ValueError("請先由這個任務的「開啟秀泰 Chrome」建立獨立瀏覽器；目前連接埠不屬於此任務。")
        return _discover_managed_target(port, page_filter)

    def _add_log(message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        app.bot_state["logs"].append(
            f"[{timestamp}] [{app.config['SHOWTIMES_JOB_NAME']}] {_redact_discord_webhooks(message)}"
        )

    app.log_local_notice = _add_log

    def _status_callback(message: str) -> None:
        _add_log(message)

    def _notification_cinema() -> str:
        """這次任務的影城：先用已存案件（同一個場次頁），沒有就用搶票途中讀到的頁面資訊。"""
        bot = app.bot_instance
        identity = _select_events_identity(getattr(bot, "_target_event_url", ""))
        if identity:
            try:
                venues = {str(case.get("venue") or "").strip() for case in cases.list()
                          if _select_events_identity(case.get("page_url")) == identity}
            except OSError:
                venues = set()
            venues.discard("")
            if len(venues) == 1:
                return venues.pop()
        context = getattr(bot, "_ticket_submission_context", None)
        return str(context.get("venue") or "").strip() if isinstance(context, dict) else ""

    def _notification_details() -> str:
        """通知用的細節：任務、活動已經在標題和欄位上，不重複列。"""
        return "\n".join(line for line in str(app.bot_state["booking_details"] or "").splitlines()
                         if not line.startswith(("任務：", "活動：")))

    def _send_flow_discord_notification(
        *,
        event_name: str,
        event_url: str,
        status: str,
        notification_kind: str,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        with notification_lock:
            if not app.bot_state["discord_enabled"]:
                app.bot_state["discord_notification_status"] = "disabled"
                return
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
                    mention_user_id=app.bot_state["discord_mention_user_id"],
                    details=_notification_details(),
                    job_name=app.config["SHOWTIMES_JOB_NAME"],
                    cinema=_notification_cinema(),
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

    async def _send_flow_discord_warning(
        *,
        event_name: str,
        event_url: str,
        message: str,
        prefix: str = "搶票警告",
    ) -> None:
        with notification_lock:
            if not app.bot_state["discord_enabled"]:
                return
            if app.bot_state["status"] == "stopped":
                return
            active_webhook = str(app.bot_state["discord_webhook_url"] or "").strip()
        if not active_webhook:
            _add_log("Discord warning notification not configured.")
            return
        try:
            notified = await send_discord(
                webhook_url=active_webhook,
                event_name=event_name,
                url=event_url,
                status=f"{prefix}：{message}",
                platform="showtimes",
                mention_user_id=app.bot_state["discord_mention_user_id"],
                details=_notification_details(),
                job_name=app.config["SHOWTIMES_JOB_NAME"],
                cinema=_notification_cinema(),
            )
            _add_log(
                "Discord warning notification sent."
                if notified
                else "Discord warning notification was rejected."
            )
        except Exception as notify_exc:
            _add_log(
                "Discord warning notification failed "
                f"({type(notify_exc).__name__})."
            )
            logger.warning(
                "Discord warning notification failed (%s)",
                type(notify_exc).__name__,
            )

    @app.route("/")
    def index():
        return render_template(
            "index.html", job_id=_job_id, job_name=app.config["SHOWTIMES_JOB_NAME"],
            debug_port=app.config["SHOWTIMES_DEBUG_PORT"],
            api_prefix="" if is_root else f"/jobs/{_job_id}",
        )

    @app.route("/api/status")
    def api_status():
        return jsonify(
            {
                "running": app.bot_state["running"],
                "mode": app.bot_state["mode"],
                "status": app.bot_state["status"],
                "logs": list(app.bot_state["logs"]),
                "discord_configured": bool(app.bot_state["discord_webhook_url"]),
                "discord_enabled": app.bot_state["discord_enabled"],
                "discord_test_status": app.bot_state["discord_test_status"],
                "discord_notification_status": app.bot_state["discord_notification_status"],
                "discord_notification_sent": app.bot_state["discord_notification_sent"],
            }
        )

    @app.route("/api/notifications/discord/enabled", methods=["POST"])
    def api_toggle_discord():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
            return jsonify({"error": "enabled must be a boolean"}), 400
        with manager.notification_lock:
            path = Path(app.config["SHOWTIMES_ENV_PATH"])
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            lines = [line for line in lines if line.partition("=")[0].strip() != "DISCORD_ENABLED"]
            lines.append(f"DISCORD_ENABLED={'true' if data['enabled'] else 'false'}")
            try:
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except OSError:
                return jsonify({"error": "無法儲存通知設定"}), 500
            manager.update_notification_settings(discord_enabled=data["enabled"])
        return jsonify({"enabled": data["enabled"]})

    @app.route("/api/notifications/discord", methods=["POST"])
    def api_configure_discord():
        if not app.bot_state["discord_enabled"]:
            return jsonify({"error": "Discord 通知已關閉，請先開啟再測試。"}), 400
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
                    mention_user_id=app.bot_state["discord_mention_user_id"],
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
            with manager.notification_lock:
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
        manager.update_notification_settings(discord_webhook_url=webhook_url)
        app.bot_state["discord_test_status"] = "sent"
        _add_log("Discord monitoring configured; test notification sent.")
        return jsonify({"status": "configured", "test_sent": True, "persistent": True})

    @app.route("/api/launch-handoff-browser", methods=["POST"])
    def api_launch_handoff_browser():
        data = request.get_json(silent=True) or {}
        try:
            debug_port = _resolve_debug_port(data)
        except (ValueError, AttributeError) as exc:
            return jsonify({"error": str(exc)}), 400
        with app.browser_launch_lock:
            if is_root:
                ok, message = _launch_handoff_browser(debug_port)
            else:
                occupied = _is_local_port_open(debug_port)
                owned = occupied and _managed_browser_owns_port(debug_port)
                if occupied and not owned:
                    return jsonify({"error": "這個連接埠不屬於此任務的獨立 Chrome，請關閉占用程式或新增另一個任務。"}), 409
                ok, message = _launch_handoff_browser(debug_port, require_new=not owned)
                if ok:
                    with manager.lock:
                        manager.browser_ports.add(debug_port)
            if ok:
                app.config["SHOWTIMES_DEBUG_PORT"] = debug_port
        if ok:
            return jsonify({"status": "ready" if _is_local_port_open(debug_port) else "launched", "message": message})
        return jsonify({"error": message}), 500

    @app.route("/api/takeover/showtimes", methods=["POST"])
    def api_takeover_showtimes():
        data = request.get_json(silent=True) or {}
        try:
            debug_port = _resolve_debug_port(data)
        except (ValueError, AttributeError) as exc:
            return jsonify({"error": str(exc)}), 400
        page_url_substring = str(data.get("page_url_substring") or "showtimes.com.tw/ticketing").strip() or "showtimes.com.tw/ticketing"
        if not _is_local_port_open(debug_port):
            return jsonify({"error": f"Chrome debugging port {debug_port} is not open"}), 400
        try:
            target_websocket = _managed_target(debug_port, page_url_substring)
            payload = asyncio.run(
                read_showtime_options(
                    cdp_url=target_websocket or f"http://127.0.0.1:{debug_port}",
                    page_url_substring=page_url_substring,
                )
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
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

    # ---------- 已存場次（所有秀泰任務共用一份）----------
    cases = _case_store_for(Path(config_path).resolve().parent / "data" / "saved_showtimes.json")

    @app.route("/api/cases", methods=["GET", "POST"])
    def api_cases():
        try:
            if request.method == "GET":
                return jsonify({"cases": cases.list()})
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "請提供要儲存的場次。"}), 400
            page_filter = str(data.get("page_url_substring") or "showtimes.com.tw/ticketing").strip()
            page = {"url": "", "title": ""}
            info = {"movie": "", "venue": ""}
            try:
                debug_port = _resolve_debug_port(data)
                if _is_local_port_open(debug_port):
                    page = _current_event_page(debug_port, page_filter)
                    if page["url"]:
                        info = _event_page_info(debug_port, page_filter, _managed_target(debug_port, page_filter))
            except (ValueError, AttributeError, httpx.HTTPError):
                pass
            # 搶票途中 Chrome 不在場次頁時，用這一輪已核對的原場次頁。
            url = page["url"] or _validated_select_events_url(
                getattr(app.bot_instance, "_target_event_url", ""))
            try:
                case = cases.save({
                    **data, "page_url": url, "venue": info.get("venue", ""),
                    "movie_title": (info.get("movie") or page["title"]) if page["url"] else "",
                })
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            return jsonify({"case": case}), 201
        except OSError:
            return jsonify({"error": "無法讀寫已存場次"}), 500

    @app.route("/api/cases/<case_id>", methods=["DELETE"])
    def api_delete_case(case_id):
        try:
            if not cases.delete(case_id):
                return jsonify({"error": "找不到這個已存場次"}), 404
        except OSError:
            return jsonify({"error": "無法讀寫已存場次"}), 500
        return jsonify({"deleted": case_id})

    @app.route("/api/navigate", methods=["POST"])
    def api_navigate():
        """Send this task's ShowTimes tab to a saved showtime page (never anywhere else)."""
        data = request.get_json(silent=True) or {}
        url = _validated_select_events_url(data.get("url")) if isinstance(data, dict) else ""
        if not url:
            return jsonify({"error": "只能前往秀泰的場次頁。"}), 400
        if app.bot_state["running"]:
            return jsonify({"error": "任務執行中，請先停止再切換場次頁"}), 409
        try:
            debug_port = _resolve_debug_port(data)
        except (ValueError, AttributeError) as exc:
            return jsonify({"error": str(exc)}), 400
        page_filter = str(data.get("page_url_substring") or "showtimes.com.tw/ticketing").strip()
        if not _is_local_port_open(debug_port):
            return jsonify({"error": f"Chrome {debug_port} 沒有開啟"}), 409
        try:
            target_websocket = _managed_target(debug_port, page_filter)
            asyncio.run(_navigate_target(
                target_websocket or f"http://127.0.0.1:{debug_port}", page_filter, url))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            logger.warning("Failed to navigate ShowTimes Chrome on %s: %s", debug_port, exc)
            return jsonify({"error": "Chrome 沒辦法前往場次頁，請確認它停在秀泰訂票頁面。"}), 409
        return jsonify({"status": "navigated", "url": url})

    @app.route("/api/start", methods=["POST"])
    def api_start():
        if not app.start_lock.acquire(blocking=False):
            return jsonify({"error": "Bot is already starting"}), 409
        try:
            if app.config["SHOWTIMES_JOB_DELETED"]:
                return jsonify({"error": "任務已刪除。"}), 404
            return _start_job()
        finally:
            app.start_lock.release()

    def _start_job():
        if app.bot_state["running"]:
            return jsonify({"error": "Bot is already running"}), 400

        request_payload = request.get_json(silent=True)
        data = request_payload if isinstance(request_payload, dict) else {}
        requested_event_name = str(data.get("event_name") or "ShowTimes Takeover").strip()
        app.bot_state["logs"].clear()
        app.bot_state["booking_details"] = f"任務：{app.config['SHOWTIMES_JOB_NAME']}（{_job_id}）"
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
            debug_port = _resolve_debug_port(
                data, cfg.showtimes.takeover.debug_port if is_root else _debug_port,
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
            seat_selection_mode = (
                str(data.get("seat_selection_mode") or "").strip()
                if "seat_selection_mode" in data
                else None
            )
            seat_anchor = (
                str(data.get("seat_anchor") or "").strip()
                if "seat_anchor" in data
                else None
            )
            manual_seat_selection = (
                as_bool(
                    data.get("manual_seat_selection"),
                    cfg.showtimes.manual_seat_selection,
                )
                if "manual_seat_selection" in data
                else None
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
                seat_selection_mode=seat_selection_mode,
                seat_anchor=seat_anchor,
                manual_seat_selection=manual_seat_selection,
                skip_concessions=skip_concessions,
                sale_time=sale_time,
                presale_code=selected_option_id,
                timing_overrides=timing_overrides,
            )
            event.name = event_name
            cfg.showtimes.ticket_fallback_index = min(20, max(0, as_int(
                data.get("ticket_fallback_index", cfg.showtimes.ticket_fallback_index),
                cfg.showtimes.ticket_fallback_index,
            )))
            cfg.showtimes.seat_url_fallback = as_bool(data.get("seat_url_fallback", False), False)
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
            target_websocket = _managed_target(
                cfg.showtimes.takeover.debug_port,
                cfg.showtimes.takeover.page_url_substring,
            )
            current_payload = asyncio.run(
                read_showtime_options(
                    cdp_url=target_websocket or cfg.showtimes.takeover.resolved_cdp_url(),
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
        app.config["SHOWTIMES_DEBUG_PORT"] = debug_port
        app.config["SHOWTIMES_RUN_COORDINATED"] = bool(target_websocket)
        app.config["SHOWTIMES_LAST_TARGET_WEBSOCKET"] = target_websocket
        app.bot_state["status"] = "running"
        _add_log(f"Event: {event.name}")
        _add_log(f"Showtime keyword: {cfg.showtimes.showtime_keyword or '(none)'}")
        if fresh_showtime is not None:
            _add_log(
                "Fresh page showtime: "
                f"option {fresh_showtime['option_id']} / {fresh_showtime['text']}"
            )
        _add_log(f"Ticket type/count: {cfg.showtimes.ticket_type} x {event.ticket_count}")
        app.bot_state["booking_details"] = (
            f"任務：{app.config['SHOWTIMES_JOB_NAME']}（{_job_id}）\n"
            f"活動：{event.name}\n場次：{cfg.showtimes.showtime_keyword or event.date_keyword or '未讀取'}"
            f"\n需求票種／張數：{cfg.showtimes.ticket_type} × {event.ticket_count}"
            f"\n選位模式：{cfg.showtimes.seat_selection_mode}"
        )
        _add_log(f"Seat selection mode: {cfg.showtimes.seat_selection_mode}")
        if cfg.showtimes.seat_selection_mode == "center_anchor":
            _add_log(f"Seat anchor: {cfg.showtimes.seat_anchor}")
        _add_log(f"Skip concessions: {cfg.showtimes.skip_concessions}")
        _add_log(f"Seat URL jump: {cfg.showtimes.seat_url_fallback}")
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
            booking_summary = app.bot_state["booking_details"]
            loop = asyncio.new_event_loop()
            bot = None
            warning_tasks: set[asyncio.Task] = set()
            try:
                asyncio.set_event_loop(loop)
                bot = ShowtimesTakeoverFlow(cfg, event, session=session)
                bot.set_status_callback(_status_callback)
                if target_websocket and hasattr(bot, "set_seat_coordinator"):
                    bot.set_seat_coordinator(manager.coordinator, owner=f"{_job_id}:{uuid4().hex}")
                if target_websocket and hasattr(bot, "set_target_websocket"):
                    bot.set_target_websocket(target_websocket)
                if hasattr(bot, "set_warning_callback"):
                    def _warning_callback(message: str) -> None:
                        task = loop.create_task(
                            _send_flow_discord_warning(
                                event_name=event.name,
                                event_url=event.url,
                                message=message,
                            )
                        )
                        warning_tasks.add(task)
                        task.add_done_callback(warning_tasks.discard)

                    bot.set_warning_callback(_warning_callback)
                if hasattr(bot, "set_availability_callback"):
                    def _availability_callback(message: str) -> None:
                        # Keep the latest sighting for the single result notification.
                        app.bot_state["booking_details"] = booking_summary + "\n" + message

                    bot.set_availability_callback(_availability_callback)
                with notification_lock:
                    if app.bot_state["status"] == "stopped":
                        return
                    app.bot_instance = bot
                success = loop.run_until_complete(bot.run())
                if hasattr(bot, "notification_details"):
                    app.bot_state["booking_details"] = booking_summary + "\n" + bot.notification_details()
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
                if bot is not None:
                    try:
                        loop.run_until_complete(bot.close())
                    except Exception:
                        logger.exception("ShowTimes bot cleanup failed")
                if warning_tasks:
                    loop.run_until_complete(
                        asyncio.gather(*warning_tasks, return_exceptions=True)
                    )
                if not loop.is_closed():
                    loop.close()
                with notification_lock:
                    app.bot_state["running"] = False
                    app.bot_instance = None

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

    @app.route("/api/reset", methods=["POST"])
    def api_reset():
        """Clear a finished run so this task can take the next showtime. Chrome is left alone."""
        if not app.start_lock.acquire(blocking=False):
            return jsonify({"error": "任務正在啟動，請稍後再試"}), 409
        try:
            with notification_lock:
                if app.bot_state["running"]:
                    return jsonify({"error": "任務執行中，請先停止再重置"}), 409
                app.bot_state.update(
                    mode="idle", status="idle", booking_details="",
                    discord_notification_status="not_sent", discord_notification_sent=False,
                )
                app.bot_state["logs"].clear()
        finally:
            app.start_lock.release()
        return jsonify({"status": "reset", "message": "已清空，可以開新任務了", "navigated": ""})

    if is_root:
        @app.route("/api/jobs", methods=["GET", "POST"])
        def api_jobs():
            if request.method == "GET":
                _cleanup_idle_seat_reservations(manager)
                return jsonify({"jobs": manager.list_jobs(), "registry_error": manager.registry_error})
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "請提供任務名稱。"}), 400
            name = data.get("name", "")
            if not isinstance(name, str) or len(name.strip()) > 60:
                return jsonify({"error": "任務名稱需為 60 字以內的文字。"}), 400
            try:
                job = manager.create(
                    name.strip(),
                    lambda job_id, job_name, port: create_app(
                        config_path, _manager=manager, _job_id=job_id,
                        _job_name=job_name, _debug_port=port,
                    ),
                    _is_local_port_open,
                )
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            except RuntimeError as exc:
                return jsonify({"error": str(exc)}), 409
            except OSError:
                return jsonify({"error": manager.registry_error or "無法儲存多開任務紀錄。"}), 500
            return jsonify({"job": job}), 201

        @app.route("/api/jobs/<job_id>/clear-reservations", methods=["POST"])
        def api_clear_job_reservations(job_id):
            with manager.lock:
                target_app = manager.apps.get(job_id)
                if target_app is None:
                    return jsonify({"error": "找不到任務。"}), 404
                result = manager.coordinator.clear_job(job_id)
                job = manager.snapshot(target_app)
            message = f"已清除 {result['cleared_count']} 席舊的本機避讓。"
            if result["retained_count"]:
                message += f"目前處理中的 {result['retained_count']} 席仍保留避讓，避免任務互撞。"
            message += "未停止任務，也未取消秀泰訂票。"
            target_app.log_local_notice(message)
            return jsonify({"status": "cleared", **result, "message": message, "job": job})

        @app.route("/api/jobs/<job_id>", methods=["DELETE"])
        def api_delete_job(job_id):
            try:
                manager.delete(job_id)
            except KeyError:
                return jsonify({"error": "找不到任務。"}), 404
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            except RuntimeError as exc:
                return jsonify({"error": str(exc)}), 409
            except OSError:
                return jsonify({"error": "無法儲存多開任務紀錄；任務尚未刪除。"}), 500
            return jsonify({"status": "deleted"})

        @app.route("/jobs/<job_id>/", defaults={"subpath": ""}, methods=["GET", "POST", "DELETE"])
        @app.route("/jobs/<job_id>/<path:subpath>", methods=["GET", "POST", "DELETE"])
        def dispatch_job(job_id, subpath):
            child = manager.get(job_id)
            if child is None or job_id == "default":
                return jsonify({"error": "找不到多開任務。"}), 404
            environ = request.environ.copy()
            environ["SCRIPT_NAME"] = environ.get("SCRIPT_NAME", "") + f"/jobs/{job_id}"
            environ["PATH_INFO"] = "/" + subpath
            return Response.from_app(child, environ)

        manager.restore(
            lambda job_id, job_name, port: create_app(
                config_path, _manager=manager, _job_id=job_id,
                _job_name=job_name, _debug_port=port,
            )
        )
        if manager.registry_error:
            logger.error("%s", manager.registry_error)

    return app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ShowTimes standalone web UI")
    parser.add_argument("--config", default="showtimes_bot/config.yaml", help="Path to showtimes config")
    parser.add_argument("--host", default="127.0.0.1", help="Web host")
    parser.add_argument("--port", type=int, default=5050, help="Web port")
    return parser


def _loopback_bind_name(host: str) -> str | None:
    candidate = (host or "").strip()
    if candidate in {"127.0.0.1", "::1", "localhost"}:
        return candidate
    if candidate.startswith("127."):
        try:
            socket.inet_pton(socket.AF_INET, candidate)
        except OSError:
            return None
        return candidate
    return None


def _avoid_macos_mdns_bind_stall() -> None:
    """Skip reverse DNS while Werkzeug binds the local ShowTimes console.

    HTTPServer.server_bind stores ``socket.getfqdn(bind_host)``. On macOS that
    lookup can wait on mDNS for tens of seconds, so port 5050 stays closed
    until the lookup times out.
    """
    if sys.platform != "darwin" or getattr(socket.getfqdn, "_showtimes_loopback_safe", False):
        return
    original = socket.getfqdn

    def getfqdn(name: str = "") -> str:
        loopback = _loopback_bind_name(name)
        if loopback is not None:
            return loopback
        return original(name)

    getfqdn._showtimes_loopback_safe = True  # type: ignore[attr-defined]
    socket.getfqdn = getfqdn


def main() -> int:
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    _configure_logging(log_dir / "showtimes_web.log")
    args = _build_parser().parse_args()
    app = create_app(args.config)
    _avoid_macos_mdns_bind_stall()
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
