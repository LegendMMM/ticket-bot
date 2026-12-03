"""Launch and verify the assistant's dedicated Chrome, never a personal profile."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from urllib.parse import urlsplit

CDP_PORT = 9444
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
MULTI_PORT_MIN = 19444
MULTI_PORT_MAX = 19543
HOME_URL = "https://www.miramarcinemas.tw/Timetable/Index?cinema=group"


class BrowserError(ValueError):
    pass


def _validate_port(port: int) -> int:
    if type(port) is not int or (port != CDP_PORT and not MULTI_PORT_MIN <= port <= MULTI_PORT_MAX):
        raise BrowserError("美麗華專用 Chrome 只接受 9444 或 19444–19543 連接埠。")
    return port


def _for_port(function, port: int, *args):
    """Keep default calls argument-free for legacy console adapters and tests."""
    return function(*args) if port == CDP_PORT else function(*args, port=port)


def app_data_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "ticket-bot"


def profile_dir(port: int = CDP_PORT) -> Path:
    port = _validate_port(port)
    name = "miramar-chrome-debug-profile" if port == CDP_PORT else f"miramar-chrome-debug-profile-{port}"
    return app_data_dir() / name


def chrome_candidates() -> list[Path]:
    return [
        Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        if (base := os.environ.get(key))
    ]


def port_is_open(port: int = CDP_PORT) -> bool:
    port = _validate_port(port)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _command_line_args(command_line: str, port: int = CDP_PORT) -> list[str]:
    port = _validate_port(port)
    argc = ctypes.c_int()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    pointer = shell32.CommandLineToArgvW(command_line, ctypes.byref(argc))
    if not pointer:
        raise BrowserError(f"無法核對 {port} 的 Chrome 啟動參數。")
    try:
        return [pointer[index] for index in range(argc.value)]
    finally:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree(pointer)


def _normalized_path(value: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(value)))


def _validate_managed_process(evidence: dict, args: list[str], port: int = CDP_PORT) -> None:
    port = _validate_port(port)
    executable = evidence.get("ExecutablePath")
    expected = {_normalized_path(item) for item in chrome_candidates() if item.is_file()}
    if not executable or _normalized_path(executable) not in expected:
        raise BrowserError(f"{port} 已由未確認的程式占用；請先關閉占用程式。")
    addresses = evidence.get("Addresses") or []
    if not addresses or any(address not in {"127.0.0.1", "::1"} for address in addresses):
        raise BrowserError(f"{port} 並非僅限本機的專用 Chrome，已拒絕接管。")
    ports = [arg.split("=", 1)[1] for arg in args if arg.startswith("--remote-debugging-port=")]
    profiles = [arg.split("=", 1)[1] for arg in args if arg.startswith("--user-data-dir=")]
    if ports != [str(port)] or len(profiles) != 1:
        raise BrowserError(f"{port} 的 Chrome 參數不符合美麗華專用瀏覽器。")
    if _normalized_path(profiles[0]) != _normalized_path(_for_port(profile_dir, port)):
        raise BrowserError(f"{port} 使用其他 Chrome 個人資料，已拒絕接管。")


def verify_managed_browser(port: int = CDP_PORT) -> None:
    port = _validate_port(port)
    if os.name != "nt":
        raise BrowserError("此控制台的專用 Chrome 啟動與接管目前只支援 Windows。")
    if not _for_port(port_is_open, port):
        raise BrowserError("請先開啟美麗華專用 Chrome，手動登入後再操作。")
    script = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$listeners = @(Get-NetTCPConnection -LocalPort __MIRAMAR_PORT__ -State Listen -ErrorAction Stop)
$owners = @($listeners.OwningProcess | Select-Object -Unique)
if ($owners.Count -ne 1) { throw 'Ambiguous listener' }
$process = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $owners[0])
@{ExecutablePath=$process.ExecutablePath; CommandLine=$process.CommandLine;
  Addresses=@($listeners.LocalAddress)} | ConvertTo-Json -Compress
""".replace("__MIRAMAR_PORT__", str(port))
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        evidence = json.loads(result.stdout)
        args = _for_port(_command_line_args, port, evidence.get("CommandLine") or "")
        _for_port(_validate_managed_process, port, evidence, args)
    except BrowserError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise BrowserError(f"無法確認 {port} 的程式與專用個人資料；已拒絕接管。") from exc


def _reset_restored_page(chrome, port: int = CDP_PORT) -> None:
    _validate_port(port)
    pages = []
    for context in chrome.contexts:
        for page in context.pages:
            try:
                parsed = urlsplit(page.url)
                is_miramar = (parsed.scheme == "https" and parsed.hostname == "www.miramarcinemas.tw"
                              and parsed.port in (None, 443) and parsed.username is None and parsed.password is None)
            except (TypeError, ValueError):
                is_miramar = False
            if is_miramar:
                pages.append(page)
    if len(pages) != 1:
        raise BrowserError("專用 Chrome 還原了多個或非美麗華分頁；請人工檢查後再啟動。")
    page = pages[0]
    if urlsplit(page.url).path.lower().rstrip("/") in {
        "/booking/seatplan", "/booking/confirm", "/booking/complete",
    }:
        raise BrowserError("專用 Chrome 還原到訂票進行中頁；已保留頁面，請人工檢查。")
    try:
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=15_000)
    except Exception as exc:
        raise BrowserError("無法將專用 Chrome 導回美麗華場次首頁；請檢查瀏覽器。") from exc
    if page.url != HOME_URL:
        raise BrowserError("專用 Chrome 未停在美麗華場次首頁；請檢查瀏覽器。")


def _reset_restored_browser_page(port: int = CDP_PORT) -> None:
    port = _validate_port(port)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            chrome = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            _for_port(_reset_restored_page, port, chrome)
    except BrowserError:
        raise
    except Exception as exc:
        raise BrowserError("無法確認專用 Chrome 的目前分頁；請檢查瀏覽器。") from exc


def launch_browser(port: int = CDP_PORT) -> str:
    port = _validate_port(port)
    if os.name != "nt":
        raise BrowserError("此啟動器目前只支援 Windows。")
    if _for_port(port_is_open, port):
        _for_port(verify_managed_browser, port)
        return "美麗華專用 Chrome 已開啟；請在該視窗完成登入。"
    executable = next((candidate for candidate in chrome_candidates() if candidate.is_file()), None)
    if executable is None:
        raise BrowserError("找不到已安裝的 Google Chrome。")
    profile = _for_port(profile_dir, port)
    profile.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [
            str(executable),
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            HOME_URL,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if _for_port(port_is_open, port):
            _for_port(verify_managed_browser, port)
            _for_port(_reset_restored_browser_page, port)
            return "專用 Chrome 已開啟。請手動登入並開啟欲訂購的場次票種頁。"
        time.sleep(0.2)
    raise BrowserError(f"Chrome 尚未開放 {port} 連線；請檢查瀏覽器後重試。")


@dataclass(frozen=True, slots=True)
class ManagedBrowser:
    """Immutable per-task connection settings without modifying module globals."""

    port: int = CDP_PORT

    def __post_init__(self):
        _validate_port(self.port)

    @property
    def CDP_PORT(self) -> int:
        return self.port

    @property
    def CDP_URL(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def launch_browser(self) -> str:
        return _for_port(launch_browser, self.port)

    def verify_managed_browser(self) -> None:
        _for_port(verify_managed_browser, self.port)
