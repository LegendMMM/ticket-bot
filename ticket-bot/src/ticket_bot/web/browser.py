"""VieShow browser infrastructure, independent of HTTP and the booking flow."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

logger = logging.getLogger(__name__)

def _is_local_port_open(port: int) -> bool:
    # A listening localhost port accepts in well under a millisecond; Windows
    # takes ~0.5-1s to refuse a closed one, so keep the wait short.
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


# 每隻 bot 各開一個 Chrome；關掉搶票用不到的背景功能，實測每隻約省 30% 記憶體
# （空白設定檔開秀泰訂票頁：506 MB → 354 MB）。登入狀態與已存密碼不受影響。
# 設 TICKET_BOT_CHROME_LEAN=0 可還原成原本的啟動方式。
_LEAN_FEATURES_OFF = ",".join((
    "Translate", "OptimizationHints", "OptimizationGuideModelDownloading", "OptimizationGuideOnDeviceModel",
    "OptimizationHintsFetching", "OptimizationTargetPrediction", "MediaRouter", "DialMediaRouteProvider",
    "GlobalMediaControls", "InterestFeedContentSuggestions", "AutofillServerCommunication",
    "CertificateTransparencyComponentUpdater", "BackForwardCache", "Prerender2", "ChromeWhatsNewUI",
    "SidePanelPinning", "ReadLater", "NtpModules", "Compose", "GlicRollout",
))
LEAN_CHROME_ARGS = (
    "--disable-extensions", "--disable-component-extensions-with-background-pages",
    "--disable-background-networking", "--disable-sync", "--disable-component-update", "--disable-default-apps",
    "--disable-domain-reliability", "--disable-client-side-phishing-detection", "--no-pings",
    "--metrics-recording-only", "--disable-breakpad", "--disable-background-mode",
    f"--disable-features={_LEAN_FEATURES_OFF}", "--disk-cache-size=52428800", "--media-cache-size=1048576",
)


def lean_chrome_args() -> list[str]:
    return [] if os.getenv("TICKET_BOT_CHROME_LEAN", "1").strip().lower() in {"0", "false", "no", "off"} else list(LEAN_CHROME_ARGS)


MAC_BROWSER_APPS = (
    ("Google Chrome.app", "Google Chrome"),
    ("Microsoft Edge.app", "Microsoft Edge"),
    ("Chromium.app", "Chromium"),
)


def _mac_browser_candidates(home: Path | None = None) -> list[str]:
    """Chrome/Edge/Chromium inside /Applications or ~/Applications (macOS)."""
    roots = [Path("/Applications"), (home or Path.home()) / "Applications"]
    return [str(root / app / "Contents" / "MacOS" / binary) for app, binary in MAC_BROWSER_APPS for root in roots]


def _detect_chrome_executable() -> str:
    """Locate a Chrome/Chromium-compatible executable (Windows, macOS or Linux)."""
    candidates = [
        os.getenv("BROWSER_EXECUTABLE_PATH", ""),
        os.getenv("CHROME_EXECUTABLE_PATH", ""),
    ]
    if sys.platform == "darwin":
        candidates += _mac_browser_candidates()
    else:
        candidates += [
            os.path.join(os.getenv("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.getenv("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.getenv("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.getenv("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(os.getenv("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(os.getenv("LOCALAPPDATA", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
    candidates += [shutil.which(name) or "" for name in ("chrome", "google-chrome", "chromium", "msedge")]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return ""


def _app_data_dir() -> Path:
    """Where the per-task Chrome profiles live (outside the project folder)."""
    if os.getenv("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def _chrome_user_data_dir(executable_path: str) -> Path:
    base = _app_data_dir()
    if "edge" in executable_path.lower():
        return base / "ticket-bot" / "edge-debug-profile"
    return base / "ticket-bot" / "chrome-debug-profile"


def _chrome_process_running() -> bool:
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/NH"],
                capture_output=True,
                text=True,
                check=False,
            )
            return "chrome.exe" in result.stdout.lower()
        if sys.platform == "darwin":
            result = subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True, text=True, check=False)
            return result.returncode == 0
    except Exception:
        return False
    return False
def _launch_handoff_browser(debug_port: int, *, port_open=None, detect=None, process_running=None, profile_id=None) -> tuple[bool, str]:
    port_open = port_open or _is_local_port_open
    detect = detect or _detect_chrome_executable
    process_running = process_running or _chrome_process_running
    if port_open(debug_port):
        return True, f"接手 Chrome 已在 127.0.0.1:{debug_port} 等待附著"

    executable_path = detect()
    if not executable_path:
        return False, "找不到 Chrome/Edge 可執行檔，請先安裝瀏覽器或確認 PATH"

    user_data_dir = _chrome_user_data_dir(executable_path)
    if profile_id is not None:
        if len(profile_id) != 32 or any(c not in "0123456789abcdef" for c in profile_id):
            raise ValueError("Invalid browser profile identity")
        user_data_dir = user_data_dir.parent / "vieshow-jobs" / profile_id
    user_data_dir.mkdir(parents=True, exist_ok=True)

    command = [
        executable_path,
        f"--remote-debugging-port={debug_port}",
        f"--user-data-dir={user_data_dir}",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        *lean_chrome_args(),
        "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx",
    ]

    # Detach Chrome from the console process so restarting the console does
    # not kill the logged-in browser (and the held booking page) with it.
    detached = 0
    if os.name == "nt":
        detached = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
        )
    try:
        try:
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=detached, start_new_session=os.name != "nt")
        except OSError:
            if not detached:
                raise
            # The parent job may forbid breakaway; still detach the console.
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=detached & ~getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
    except Exception as exc:
        logger.exception("Failed to launch handoff browser")
        return False, f"無法啟動接手 Chrome: {exc}"

    deadline = time.time() + 12.0
    while time.time() < deadline:
        if port_open(debug_port):
            return True, (
                "接手 Chrome 已開啟。請先在 Chrome 中登入、過 Cloudflare，"
                "並手動選好影城、電影與場次，停在 booking.aspx 規定頁後再回來按「開始接手」。"
            )
        time.sleep(0.25)

    if process_running():
        return False, (
            f"Chrome 已啟動，但 127.0.0.1:{debug_port} 沒有開啟偵錯埠。"
            "Chrome 可能忽略了偵錯旗標，或被本機安全軟體阻擋。請關閉剛開的接手視窗後再重試。"
        )

    return False, (
        f"Chrome 啟動後沒有在 127.0.0.1:{debug_port} 開啟偵錯埠。"
        "請確認 Chrome 可以正常啟動，然後重新嘗試。"
    )


def _fetch_takeover_showtimes(*, debug_port: int, page_url_substring: str) -> list[dict]:
    from ticket_bot.vieshow_takeover_v3 import read_showtime_options

    cdp_url = f"http://127.0.0.1:{debug_port}"
    return asyncio.run(read_showtime_options(cdp_url=cdp_url, page_url_substring=page_url_substring))


VIESHOW_TICKET_HOME = "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"


# /vsTicketing/, /vsTicketingSP3/ (special screenings), ... all serve showtimes.
SHOWTIME_PAGE_URL = re.compile(r"^https://www\.vscinemas\.com\.tw/vsTicketing[A-Za-z0-9]{0,8}/ticketing/ticket\.aspx\?", re.I)


def is_showtime_page_url(url: object) -> bool:
    """A VieShow ticket.aspx page for one movie (the page a case returns to)."""
    text = str(url or "")
    return bool(SHOWTIME_PAGE_URL.match(text)) and "movie=" in text and len(text) <= 500


# The ticket page (選票種) of one showtime, e.g.
# https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on&cinemacode=1&txtSessionId=1889380
TICKET_PAGE_URL = re.compile(
    r"^https://sales\.vscinemas\.com\.tw/(?:VieShow|Live)Ticket[A-Za-z0-9]{1,4}/\?[^#\s]*\btxtSessionId=(\d+)", re.I
)


def is_ticket_page_url(url: object) -> bool:
    text = str(url or "")
    return bool(TICKET_PAGE_URL.match(text)) and len(text) <= 500


def ticket_page_key(url: object) -> str:
    """Identity of a ticket page: site + cinema + session (other params ignored)."""
    text = str(url or "")
    match = TICKET_PAGE_URL.match(text)
    if not match or len(text) > 500:
        return ""
    site = text.split("/", 4)[3].lower()
    cinema = re.search(r"[?&]cinemacode=([^&#]*)", text, re.I)
    return f"{site}|{(cinema.group(1) if cinema else '').lower()}|{match.group(1)}"


READ_BOOKING_PAGE_JS = """
(() => {
  const params = new URLSearchParams(location.search);
  const movie = params.get("movie") || "";
  const cinema = params.get("cinema") || "";
  const txt = (n) => String((n && (n.innerText || n.textContent)) || "").replace(/\\s+/g, " ").trim();
  const linkText = (test) => {
    for (const a of document.querySelectorAll("a[href]")) {
      const href = a.getAttribute("href") || "";
      if (test(href) && txt(a)) return txt(a);
    }
    return "";
  };
  // The cinema is picked from a <select> (option value "6|KS"); movies are links.
  const cinemaOption = cinema ? Array.from(document.querySelectorAll("option")).find((o) => o.value === cinema) : null;
  return {
    url: location.href,
    movieTitle: movie ? linkText((h) => h.includes("movie=" + movie)) : "",
    cinemaName: cinemaOption ? txt(cinemaOption)
      : (cinema ? linkText((h) => h.includes("cinema=" + cinema) && !h.includes("movie=")) : ""),
  };
})()
"""


async def _read_booking_page(debug_port: int, page_url_substring: str) -> dict:
    from ticket_bot.browser.cdp_takeover import CDPTakeoverEngine

    cdp = CDPTakeoverEngine(command_timeout=5.0)
    await cdp.connect(cdp_url=f"http://127.0.0.1:{debug_port}", page_url_substring=page_url_substring)
    try:
        info = await cdp.evaluate(READ_BOOKING_PAGE_JS)
    finally:
        await cdp.close()
    return info if isinstance(info, dict) else {}


def _current_booking_page(debug_port: int, page_url_substring: str = "vscinemas.com.tw", *, port_open=None) -> dict:
    """URL, movie and cinema of the task's open VieShow tab ({} if unavailable)."""
    port_open = port_open or _is_local_port_open
    if not port_open(debug_port):
        return {}
    try:
        info = asyncio.run(_read_booking_page(debug_port, page_url_substring))
    except Exception as exc:
        logger.warning("Failed to read the handoff page on %s: %s", debug_port, exc)
        return {}
    return {"url": str(info.get("url") or ""), "movie_title": str(info.get("movieTitle") or "")[:120],
            "cinema_name": str(info.get("cinemaName") or "")[:120]}


async def _navigate_target(debug_port: int, page_url_substring: str, url: str) -> None:
    from ticket_bot.browser.cdp_takeover import CDPTakeoverEngine

    cdp = CDPTakeoverEngine(command_timeout=5.0)
    await cdp.connect(cdp_url=f"http://127.0.0.1:{debug_port}", page_url_substring=page_url_substring)
    try:
        await cdp._send("Page.navigate", {"url": url})  # noqa: SLF001
    finally:
        await cdp.close()


def _navigate_handoff_browser(debug_port: int, url: str, page_url_substring: str = "vscinemas.com.tw",
                              *, port_open=None) -> tuple[bool, str]:
    """Send the task's booking tab to a VieShow page (never anywhere else)."""
    port_open = port_open or _is_local_port_open
    if not (str(url).startswith("https://www.vscinemas.com.tw/") or is_ticket_page_url(url)):
        url = VIESHOW_TICKET_HOME
    if not port_open(debug_port):
        return False, f"Chrome {debug_port} 沒有開啟"
    try:
        asyncio.run(_navigate_target(debug_port, page_url_substring, url))
    except Exception as exc:
        logger.warning("Failed to navigate handoff browser on %s: %s", debug_port, exc)
        return False, f"Chrome {debug_port} 沒辦法回到場次頁：{exc}"
    return True, url


async def _focus_target(debug_port: int, page_url_substring: str) -> dict:
    """Bring the task's Chrome window and booking tab to the foreground."""
    from ticket_bot.browser.cdp_takeover import CDPTakeoverEngine

    cdp = CDPTakeoverEngine(command_timeout=3.0)
    target = await cdp.connect(cdp_url=f"http://127.0.0.1:{debug_port}", page_url_substring=page_url_substring)
    try:
        try:
            window = await cdp._send("Browser.getWindowForTarget", {})  # noqa: SLF001
        except Exception:
            window = {}
        window_id = (window or {}).get("windowId")
        if window_id is not None:
            original = str(((window or {}).get("bounds") or {}).get("windowState") or "normal")
            # Minimize-then-restore is what reliably raises a window on Windows;
            # restore to the user's own state so a maximized window stays maximized.
            restore = original if original in {"maximized", "fullscreen"} else "normal"
            for state in ("minimized", restore):
                try:
                    await cdp._send(  # noqa: SLF001
                        "Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": state}}
                    )
                except Exception:
                    pass
                await asyncio.sleep(0.25)
        await cdp._send("Page.bringToFront", {})  # noqa: SLF001
    finally:
        await cdp.close()
    return {"url": target.url, "title": target.title}


def _focus_handoff_browser(debug_port: int, page_url_substring: str = "vscinemas.com.tw", *, port_open=None) -> tuple[bool, str, dict]:
    port_open = port_open or _is_local_port_open
    if not port_open(debug_port):
        return False, f"這個任務的 Chrome 還沒開啟（127.0.0.1:{debug_port}），請先按「開啟 Chrome」。", {}
    try:
        info = asyncio.run(_focus_target(debug_port, page_url_substring))
    except Exception as exc:
        logger.warning("Failed to focus handoff browser on %s: %s", debug_port, exc)
        return False, f"無法切換到 Chrome {debug_port}：{exc}", {}
    return True, f"已切換到 Chrome {debug_port}", info
