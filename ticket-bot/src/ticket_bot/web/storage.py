"""Atomic storage for non-secret console preferences."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid

from ticket_bot.vieshow_takeover_v3.timing import setting_keys as _timing_setting_keys

SETTING_KEYS = frozenset({
    "attach_debug_port", "attach_page_url_substring", "ticket_count", "ticket_type",
    "seat_preference", "watch_interval", "sale_time_date", "sale_time_time",
    "sale_time_enabled", "movie_keyword", "theater_code", "theater_keyword",
    "showtime_keyword", "selected_showtime_value",
}) | _timing_setting_keys()


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()

    def read(self) -> dict:
        with self.lock:
            if not self.path.exists():
                return {}
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("儲存的控制台設定格式不正確")
            return {key: value for key, value in data.items() if key in SETTING_KEYS}

    def save(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("設定必須是 JSON 物件")
        safe = {key: value for key, value in data.items() if key in SETTING_KEYS}
        if any(not isinstance(v, (str, bool, int, float)) for v in safe.values()):
            raise ValueError("設定欄位必須是文字或數值")
        with self.lock:
            merged = {**self.read(), **safe}
            atomic_write(self.path, json.dumps(merged, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
            return merged


CASE_SETTING_KEYS = SETTING_KEYS - {"attach_debug_port"}
MAX_CASES = 50


class CaseStore:
    """Saved booking presets ("案件") shared by every console job.

    A case snapshots non-secret settings plus the chosen showtime so a retry
    can start without re-reading the showtime list. The Chrome debug port is
    excluded because each job owns its own browser.
    """

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()

    def list(self) -> list[dict]:
        with self.lock:
            if not self.path.exists():
                return []
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [case for case in data if isinstance(case, dict)] if isinstance(data, list) else []

    def _write(self, cases: list[dict]) -> None:
        atomic_write(self.path, json.dumps(cases, ensure_ascii=False, indent=2, allow_nan=False) + "\n")

    def save(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("案件必須是 JSON 物件")
        raw_settings = data.get("settings", {})
        if not isinstance(raw_settings, dict):
            raise ValueError("案件設定必須是 JSON 物件")
        values = {key: value for key, value in raw_settings.items() if key in CASE_SETTING_KEYS}
        if any(not isinstance(v, (str, bool, int, float)) for v in values.values()):
            raise ValueError("案件欄位必須是文字或數值")
        showtime = {
            key: str(data.get(key, "") or "").strip()[:200]
            for key in ("selected_showtime_option_id", "selected_showtime_value", "showtime_text")
        }
        name = str(data.get("name", "") or "").strip()[:120] or showtime["showtime_text"] or "未命名案件"
        page_url = str(data.get("page_url", "") or "").strip()
        from ticket_bot.web.browser import is_showtime_page_url

        if not is_showtime_page_url(page_url):
            page_url = ""  # only ever send Chrome back to a VieShow showtime page
        place = {key: str(data.get(key, "") or "").strip()[:120] for key in ("movie_title", "cinema_name")}
        case = {"id": uuid.uuid4().hex[:12], "name": name, "created_at": int(time.time()),
                "settings": values, **showtime, "page_url": page_url, **place}
        with self.lock:
            cases = [case, *self.list()][:MAX_CASES]
            self._write(cases)
        return case

    def save_ticket_page(self, data: dict) -> tuple[dict, bool]:
        """Save a ticket page reached during a run as a case that starts there.

        One case per showtime (same site + cinema + session id): returns the
        existing case and False when it is already saved.
        """
        from ticket_bot.web.browser import is_showtime_page_url, ticket_page_key

        ticket_url = str(data.get("ticket_url", "") or "").strip()
        key = ticket_page_key(ticket_url)
        if not key:
            raise ValueError("不是威秀的票種頁網址")
        raw_settings = data.get("settings", {})
        values = {k: v for k, v in (raw_settings if isinstance(raw_settings, dict) else {}).items()
                  if k in CASE_SETTING_KEYS and isinstance(v, (str, bool, int, float))}
        place = {k: str(data.get(k, "") or "").strip()[:120] for k in ("movie_title", "cinema_name")}
        showtime_text = str(data.get("showtime_text", "") or "").strip()[:200]
        page_url = str(data.get("page_url", "") or "").strip()
        with self.lock:
            cases = self.list()
            existing = next((c for c in cases if ticket_page_key(c.get("ticket_url")) == key), None)
            if existing is not None:
                return existing, False
            count = str(values.get("ticket_count") or "").strip()
            name = " · ".join(part for part in (
                place["movie_title"], showtime_text, f"{count} 張" if count else "", "票種頁直達") if part)
            case = {"id": uuid.uuid4().hex[:12], "name": name[:120], "created_at": int(time.time()),
                    "settings": values, "selected_showtime_option_id": "", "selected_showtime_value": "",
                    "showtime_text": showtime_text, "page_url": page_url if is_showtime_page_url(page_url) else "",
                    "ticket_url": ticket_url, **place}
            self._write([case, *cases][:MAX_CASES])
        return case, True

    def delete(self, case_id: str) -> bool:
        with self.lock:
            cases = self.list()
            kept = [case for case in cases if case.get("id") != case_id]
            if len(kept) == len(cases):
                return False
            self._write(kept)
            return True
