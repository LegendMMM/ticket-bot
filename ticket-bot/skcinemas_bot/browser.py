"""Launch and verify the assistant's dedicated Chrome, never a personal profile."""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import socket
import subprocess
import time

CDP_PORT = 9556
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
HOME_URL = "https://www.skcinemas.com/Booking/Booking"


class BrowserError(ValueError):
    pass


def app_data_dir() -> Path:
    return (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "ticket-bot"
    )


def profile_dir() -> Path:
    return app_data_dir() / "skcinemas-chrome-debug-profile"


def chrome_candidates() -> list[Path]:
    return [
        Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        if (base := os.environ.get(key))
    ]


def port_is_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", CDP_PORT), timeout=0.3):
            return True
    except OSError:
        return False


def _command_line_args(command_line: str) -> list[str]:
    argc = ctypes.c_int()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_int),
    ]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    pointer = shell32.CommandLineToArgvW(command_line, ctypes.byref(argc))
    if not pointer:
        raise BrowserError("無法核對 9556 的 Chrome 啟動參數。")
    try:
        return [pointer[index] for index in range(argc.value)]
    finally:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree(pointer)


def _normalized_path(value: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(value)))


def _validate_managed_process(evidence: dict, args: list[str]) -> None:
    executable = evidence.get("ExecutablePath")
    expected = {
        _normalized_path(item) for item in chrome_candidates() if item.is_file()
    }
    if not executable or _normalized_path(executable) not in expected:
        raise BrowserError("9556 已由未確認的程式占用；請先關閉占用程式。")
    addresses = evidence.get("Addresses") or []
    if not addresses or any(
        address not in {"127.0.0.1", "::1"} for address in addresses
    ):
        raise BrowserError("9556 並非僅限本機的專用 Chrome，已拒絕接管。")
    ports = [
        arg.split("=", 1)[1]
        for arg in args
        if arg.startswith("--remote-debugging-port=")
    ]
    profiles = [
        arg.split("=", 1)[1] for arg in args if arg.startswith("--user-data-dir=")
    ]
    if ports != [str(CDP_PORT)] or len(profiles) != 1:
        raise BrowserError("9556 的 Chrome 參數不符合新光專用瀏覽器。")
    if _normalized_path(profiles[0]) != _normalized_path(profile_dir()):
        raise BrowserError("9556 使用其他 Chrome 個人資料，已拒絕接管。")


def verify_browser() -> None:
    if os.name != "nt":
        raise BrowserError("此控制台的專用 Chrome 啟動與接管目前只支援 Windows。")
    if not port_is_open():
        raise BrowserError("請先開啟新光專用 Chrome，手動登入後再操作。")
    script = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$listeners = @(Get-NetTCPConnection -LocalPort 9556 -State Listen -ErrorAction Stop)
$owners = @($listeners.OwningProcess | Select-Object -Unique)
if ($owners.Count -ne 1) { throw 'Ambiguous listener' }
$process = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $owners[0])
@{ExecutablePath=$process.ExecutablePath; CommandLine=$process.CommandLine;
  Addresses=@($listeners.LocalAddress)} | ConvertTo-Json -Compress
"""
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
        args = _command_line_args(evidence.get("CommandLine") or "")
        _validate_managed_process(evidence, args)
    except BrowserError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise BrowserError("無法確認 9556 的程式與專用個人資料；已拒絕接管。") from exc


def launch_browser() -> str:
    if os.name != "nt":
        raise BrowserError("此啟動器目前只支援 Windows。")
    if port_is_open():
        verify_browser()
        return "新光專用 Chrome 已開啟；請在該視窗完成登入。"
    executable = next(
        (candidate for candidate in chrome_candidates() if candidate.is_file()), None
    )
    if executable is None:
        raise BrowserError("找不到已安裝的 Google Chrome。")
    profile_dir().mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [
            str(executable),
            f"--remote-debugging-port={CDP_PORT}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir()}",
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
        if port_is_open():
            verify_browser()
            return "專用 Chrome 已開啟。保留新光訂票頁，核對控制台設定後即可開始。"
        time.sleep(0.2)
    raise BrowserError("Chrome 尚未開放 9556 連線；請檢查瀏覽器後重試。")


verify_managed_browser = verify_browser
