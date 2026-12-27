"""影城搶票派遣板：把每一家影城的 BOT 放在同一個視窗、同一份任務清單、同一個埠。

一家影城一隻 BOT，流程與設定都在它自己的資料夾。派遣板只透過共同合約
（ticket_bot.contract）跟 BOT 講話：列任務、開 Chrome、開始、停止、重置、共用的 Discord。
要接新的影城，在 default_bots 加一行就好，這個檔其他地方不用動。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from flask import Flask, jsonify, render_template, request  # noqa: E402
from werkzeug.middleware.dispatcher import DispatcherMiddleware  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from showtimes_bot import web_app as showtimes_web  # noqa: E402 - 只借用它的紀錄格式與找 Chrome 的工具
from ticket_bot import contract  # noqa: E402
from ticket_bot.contract import BotError  # noqa: E402
from ticket_bot.web.notifications import redact  # noqa: E402

logger = logging.getLogger("cinema_app")

SERVICE_NAME = "cinema-app-v3"
DEFAULT_PORT = 5100
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def default_bots(vieshow_config: str | Path | None = None, showtimes_config: str | Path | None = None,
                 miramar_config: str | Path | None = None, *, port_open=_port_open, failed: list | None = None) -> list:
    """派遣板上有哪些 BOT，依顯示順序。接一家新影城就在這裡加一行。

    某一家載入失敗只會少那一家（名稱記在 failed），其他家照常可用。
    """
    bots: list = []

    def vieshow():
        from ticket_bot.web.contract import VieShowBot
        return VieShowBot(vieshow_config or ROOT / "config.yaml")

    def showtimes():
        from showtimes_bot.contract import ShowtimesBot
        return ShowtimesBot(showtimes_config or ROOT / "showtimes_bot" / "config.yaml", port_open=port_open)

    def miramar():
        from miramar_bot.contract import MiramarBot
        # 美麗華的 Discord 預設沿用秀泰的設定檔。
        env_path = next((bot.env_path for bot in bots if bot.key == "s"), None)
        return MiramarBot(miramar_config, port_open=port_open, env_path=env_path)

    for label, build in (("威秀", vieshow), ("秀泰", showtimes), ("美麗華", miramar)):
        try:
            bots.append(build())
        except Exception:
            logger.exception("%s BOT 載入失敗，派遣板先不顯示它", label)
            if failed is not None:
                failed.append(label)
    return bots


def create_app(vieshow_config: str | Path | None = None, showtimes_config: str | Path | None = None,
               miramar_config: str | Path | None = None, *, port_open=_port_open, bots: list | None = None) -> Flask:
    failed: list[str] = []
    if bots is None:
        bots = default_bots(vieshow_config, showtimes_config, miramar_config, port_open=port_open, failed=failed)
    by_key = {bot.key: bot for bot in bots}

    app = Flask(__name__, template_folder="templates", static_folder="static")
    # last_seen / bye_at: when a console page last talked to us / said it was closing.
    presence = {"last_seen": time.monotonic(), "bye_at": 0.0}

    def any_running() -> bool:
        return any(bot.running() for bot in bots)

    def calm_ports() -> list[int]:
        """Chromes whose endless loading animations should be paused right now (see cinema_app.calm)."""
        return [port for bot in bots if hasattr(bot, "calm_ports") for port in bot.calm_ports()]

    app.extensions.update(cinema_bots=bots, cinema_presence=presence, cinema_any_running=any_running,
                          cinema_calm_ports=calm_ports)

    @app.before_request
    def local_console_only():
        """BOT 的動作只接受這個控制台頁面送來的請求，不接受其他網站代發。"""
        bound = str(request.environ.get("SERVER_NAME", ""))
        if bound in LOOPBACK and request.host.rsplit(":", 1)[0] not in LOOPBACK:
            return jsonify(error="只接受本機的控制台。"), 403
        origin = request.headers.get("Origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin != request.host_url.rstrip("/"):
            return jsonify(error="拒絕其他網站的請求。"), 403
        if request.path != "/api/bye":
            presence["last_seen"] = time.monotonic()
        return None

    @app.post("/api/bye")
    def bye():
        """The console window is closing (or reloading); see _exit_when_unused."""
        presence["bye_at"] = time.monotonic()
        return "", 204

    # 每隻 BOT 自己的 HTTP API（只給它自己的設定面板用）。
    mounts = {prefix: wsgi for bot in bots for prefix, wsgi in bot.mounts.items()}
    app.wsgi_app = DispatcherMiddleware(app.wsgi_app, mounts)

    def payload() -> dict:
        data = request.get_json(silent=True)
        if data is None and not request.data:
            return {}
        if not isinstance(data, dict):
            raise ValueError("請傳送 JSON 物件")
        return data

    def bot_of(key: str):
        if key not in by_key:
            raise BotError("派遣板上沒有這家影城。", 404)
        return by_key[key]

    def optional(bot, name: str):
        method = getattr(bot, name, None)
        if method is None:
            raise BotError(f"{bot.label}沒有這個功能。", 404)
        return method

    @app.errorhandler(ValueError)
    def invalid_request(exc):
        return jsonify(error=redact(exc)), 400

    @app.errorhandler(BotError)
    def bot_refused(exc):
        return jsonify(error=redact(exc.message), **exc.extra), exc.status

    @app.errorhandler(500)
    def internal_error(_exc):
        return jsonify(error="派遣板發生未預期的錯誤，請看啟動視窗或 logs 裡的紀錄。"), 500

    def describe_all() -> list[dict]:
        return [bot.describe() for bot in bots]

    @app.get("/")
    def index():
        return render_template("console.html", bots=describe_all(), service=SERVICE_NAME)

    @app.get("/api/health")
    def health():
        legacy = [bot.label for bot in bots
                  if str(bot.legacy_port) != str(request.environ.get("SERVER_PORT")) and port_open(bot.legacy_port)]
        return jsonify(status="ok", service=SERVICE_NAME, legacy_consoles=legacy)

    @app.get("/api/bots")
    def list_bots():
        return jsonify(bots=describe_all())

    @app.get("/api/jobs")
    def jobs():
        merged, warnings = [], [f"{label} BOT 載入失敗，請看啟動紀錄。" for label in failed]
        for bot in bots:
            try:    # 一隻 BOT 出問題，其他家的任務照常顯示
                merged += [dict(job, uid=f"{bot.key}:{job['id']}", platform=bot.key) for job in bot.jobs()]
                warning = bot.warning() if hasattr(bot, "warning") else ""
            except Exception:
                logger.exception("%s 的任務清單讀取失敗", bot.label)
                warning = f"{bot.label}的任務清單讀取失敗。"
            if warning:
                warnings.append(warning)
        return jsonify(jobs=merged, warning=" ".join(warnings))

    @app.post("/api/bots/<key>/jobs")
    def create_job(key):
        bot = bot_of(key)
        job = bot.create_job(str(payload().get("name") or "").strip())
        return jsonify({**job, "uid": f"{bot.key}:{job['id']}", "platform": bot.key}), 201

    @app.route("/api/bots/<key>/jobs/<job_id>", methods=["PATCH", "DELETE"])
    def change_job(key, job_id):
        bot = bot_of(key)
        if request.method == "DELETE":
            bot.delete_job(job_id)
            return jsonify(status="deleted")
        return jsonify(bot.rename_job(job_id, str(payload().get("name") or "").strip()))

    @app.get("/api/bots/<key>/jobs/<job_id>/status")
    def job_status(key, job_id):
        return jsonify(bot_of(key).status(job_id))

    @app.get("/api/bots/<key>/jobs/<job_id>/settings")
    def job_settings(key, job_id):
        return jsonify(settings=optional(bot_of(key), "settings")(job_id))

    @app.post("/api/bots/<key>/jobs/<job_id>/<verb>")
    def job_verb(key, job_id, verb):
        bot, body = bot_of(key), payload()
        if verb == "browser":
            return jsonify(bot.launch_browser(job_id, body))
        if verb == "focus":
            return jsonify(bot.focus_browser(job_id))
        if verb == "start":
            return jsonify(bot.start(job_id, body))
        if verb == "stop":
            return jsonify(bot.stop(job_id))
        if verb == "reset":
            return jsonify(bot.reset(job_id, body))
        if verb == "inspect":
            return jsonify(optional(bot, "inspect")(job_id))
        raise BotError("派遣板沒有這個動作。", 404)

    @app.post("/api/bots/<key>/jobs/<job_id>/actions/<name>")
    def job_action(key, job_id, name):
        return jsonify(optional(bot_of(key), "action")(job_id, name))

    def discord_state() -> dict:
        states = {bot.key: bot.discord() for bot in bots}
        shared = states[bots[0].key] if bots else {"enabled": False, "mention_user_id": ""}
        remote = app.extensions.get("cinema_discord_remote")
        return {"enabled": shared["enabled"], "mention_user_id": shared["mention_user_id"],
                "configured": {key: bool(state["configured"]) for key, state in states.items()},
                "remote": remote.state() if remote is not None else {"configured": False, "online": False, "error": ""}}

    @app.get("/api/discord")
    def discord():
        return jsonify(discord_state())

    @app.post("/api/discord/preferences")
    def discord_preferences():
        preferences = contract.discord_preferences(payload())
        broken = []
        for bot in bots:
            try:
                bot.apply_discord(preferences)
            except (OSError, BotError):
                logger.warning("%s 的通知設定寫入失敗", bot.label)
                broken.append(bot.label)
        if broken:
            return jsonify(error=f"{'、'.join(broken)}的通知設定寫入失敗，其他影城已儲存"), 500
        return jsonify(discord_state())

    @app.post("/api/discord/webhook")
    def discord_webhook():
        """第一隻 BOT 送一則測試訊息，成功後每一隻都改用這個 Webhook。"""
        webhook = str(payload().get("webhook_url", "")).strip()
        if not bots:
            raise BotError("派遣板上沒有任何 BOT。", 409)
        first, *others = bots
        try:
            sent = first.apply_webhook(webhook, test=True)
        except (ValueError, BotError):
            raise
        except OSError:
            return jsonify(error="Discord 測試或設定儲存失敗，請確認連線與檔案權限"), 500
        except Exception as exc:
            logger.warning("Discord webhook test failed (%s)", type(exc).__name__)
            return jsonify(error="Discord 測試失敗，請確認 Webhook 與連線"), 502
        if not sent:
            return jsonify(error="Discord 拒絕了這個 Webhook 的測試訊息"), 502
        broken = []
        for bot in others:
            try:
                bot.apply_webhook(webhook, test=False)
            except (OSError, ValueError, BotError):
                broken.append(bot.label)
        if broken:
            return jsonify(error=f"{first.label}已儲存，但{'、'.join(broken)}的 Webhook 寫入失敗"), 500
        return jsonify(status="configured", test_sent=True, **discord_state())

    return app


def _configure_logging() -> None:
    """Console output for everything; ShowTimes keeps writing its own log file."""
    formatter = showtimes_web._SecretRedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    stream = logging.StreamHandler()
    log_dir = ROOT / "showtimes_bot" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    showtimes_file = logging.FileHandler(log_dir / "showtimes_web.log", encoding="utf-8")
    showtimes_file.addFilter(
        lambda record: record.name.startswith(("showtimes_bot", "ticket_bot.showtimes"))
    )
    for handler in (stream, showtimes_file):
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[stream, showtimes_file], force=True)
    for noisy in ("httpx", "httpcore", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def open_window(url: str, *, as_app: bool = True) -> None:
    """Open the console in a chromeless app window when Chrome/Edge is around."""
    if as_app:
        candidates = [showtimes_web._detect_chrome_executable()]
        for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES")):
            if base:
                candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
        for executable in candidates:
            if executable and Path(executable).exists():
                try:
                    subprocess.Popen([executable, f"--app={url}"],  # noqa: S603 - fixed local browser
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                except OSError:
                    continue
    webbrowser.open(url)


def _running_service(url: str) -> str:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=2) as response:  # noqa: S310 - loopback only
            return str(json.loads(response.read().decode("utf-8")).get("service", ""))
    except Exception:
        return ""


def _exit_when_unused(app: Flask, server, *, idle_seconds: float = 150.0, bye_grace: float = 4.0,
                      interval: float = 2.0, clock=time.monotonic, sleep=time.sleep) -> None:
    """桌面 App 模式：視窗關掉且沒有 bot 在跑，就結束程式。

    有 bot 在執行時不會結束（關錯視窗不會中斷搶票，再開一次捷徑就回到派遣板）。
    頁面關閉時會通知 /api/bye；idle_seconds 是沒收到通知時的保險，
    要大於瀏覽器對背景頁面的計時器節流（約 1 分鐘）。
    """
    presence, any_running = app.extensions["cinema_presence"], app.extensions["cinema_any_running"]
    while True:
        sleep(interval)
        if any_running():
            continue
        now, last, said_bye = clock(), presence["last_seen"], presence["bye_at"]
        closed = said_bye and last <= said_bye and now - said_bye > bye_grace
        if closed or now - last > idle_seconds:
            logger.info("控制台視窗已關閉且沒有 bot 在執行，結束程式。")
            server.shutdown()
            return


def install_shortcut() -> Path:
    """在桌面建立「影城搶票」捷徑：不開命令列視窗，直接開 App 視窗。"""
    pythonw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        raise FileNotFoundError(f"找不到 {pythonw}，請先建立專案的 .venv。")
    script = (
        "$desktop = [Environment]::GetFolderPath('Desktop'); "
        "$path = Join-Path $desktop '影城搶票.lnk'; "
        "$link = (New-Object -ComObject WScript.Shell).CreateShortcut($path); "
        "$link.TargetPath = $env:CINEMA_PYTHONW; "
        "$link.Arguments = '-m cinema_app.app --window'; "
        "$link.WorkingDirectory = $env:CINEMA_ROOT; "
        "$link.IconLocation = $env:CINEMA_ICON; "
        "$link.Description = '影城搶票派遣板（威秀＋秀泰＋美麗華）'; "
        "$link.Save(); "
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; Write-Output $path"
    )
    env = {**os.environ, "CINEMA_PYTHONW": str(pythonw), "CINEMA_ROOT": str(ROOT),
           "CINEMA_ICON": str(ROOT / "cinema_app" / "static" / "app.ico")}
    done = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script],  # noqa: S603, S607
                          env=env, capture_output=True, check=True)
    return Path(done.stdout.decode("utf-8").strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="影城搶票派遣板（威秀＋秀泰＋美麗華）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="只啟動服務，不開視窗")
    parser.add_argument("--browser-tab", action="store_true", help="用一般瀏覽器分頁開，不用 App 視窗")
    parser.add_argument("--window", action="store_true", help="桌面 App 模式：視窗關掉且沒有 bot 在跑就結束程式")
    parser.add_argument("--install-shortcut", action="store_true", help="在桌面建立「影城搶票」捷徑後結束")
    args = parser.parse_args(argv)
    os.chdir(ROOT)  # every bot resolves relative paths from the project root
    if args.install_shortcut:
        print(f"已建立捷徑：{install_shortcut()}")
        return 0
    if sys.stdout is None or sys.stderr is None:  # pythonw.exe: no console, keep output in a log file
        (ROOT / "logs").mkdir(exist_ok=True)
        sys.stdout = sys.stderr = open(ROOT / "logs" / "cinema_app.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    url = f"http://{args.host}:{args.port}"

    if _port_open(args.port, args.host):
        service = _running_service(url)
        if service == SERVICE_NAME:
            print(f"影城搶票已在執行：{url}")
            if not args.no_browser:
                open_window(url, as_app=not args.browser_tab)
            return 0
        if service.startswith("cinema-app"):
            # 更新前啟動的派遣板還在跑：開它的視窗，頁面會提示先把它關掉再重開。
            print(f"舊版的影城搶票還在執行：{url}。請關掉它的視窗（或啟動它的命令列視窗），幾秒後再開一次。")
            if not args.no_browser:
                open_window(url, as_app=not args.browser_tab)
            return 1
        print(f"[錯誤] {args.port} 埠被其他程式占用，可用 --port 換一個。")
        return 1

    _configure_logging()
    app = create_app()
    bots = app.extensions["cinema_bots"]
    server = make_server(args.host, args.port, app, threaded=True)
    print(f"\n影城搶票派遣板（{'＋'.join(bot.label for bot in bots)}）：{url}")
    for bot in bots:
        if _port_open(bot.legacy_port, args.host):
            print(f"[注意] {bot.label}自己的控制台還開在 {bot.legacy_port} 埠。請關掉它，避免兩邊同時操作同一個 Chrome。")
    from cinema_app import discord_remote
    remote = discord_remote.start(bots, ROOT)
    app.extensions["cinema_discord_remote"] = remote
    if remote is not None:
        print("Discord 遙控：連線中（狀態卡與按鈕會出現在指定頻道）")
    if os.getenv("CINEMA_APP_CALM", "1").strip().lower() not in {"0", "false", "no", "off"}:
        from cinema_app.calm import calm_loop
        threading.Thread(target=calm_loop, args=(app.extensions["cinema_calm_ports"],), daemon=True).start()
    if args.window:
        threading.Thread(target=_exit_when_unused, args=(app, server), daemon=True).start()
    elif sys.stdout.isatty():  # background runs (start_cinema_app.command) write to a log instead
        print("關掉這個視窗或按 Ctrl+C 會停止所有執行中的 bot。\n")
    if not args.no_browser:
        threading.Timer(0.8, open_window, args=(url,), kwargs={"as_app": not args.browser_tab}).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
