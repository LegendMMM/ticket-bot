"""已存場次：把秀泰的場次頁網址、選好的場次與設定存起來，重試時一鍵套用。

所有秀泰任務共用同一份清單（每個任務有自己的 Chrome，所以不存連接埠）。
只會存秀泰的場次頁網址，套用時 Chrome 也只會被帶回那種頁面。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import threading
import time
import uuid

from ticket_bot.showtimes_takeover.flow import _validated_select_events_url
from ticket_bot.web.storage import atomic_write

MAX_CASES = 50
_MAX_SETTINGS = 40
_stores: dict[Path, "CaseStore"] = {}
_stores_lock = threading.Lock()


def _scalars(raw) -> dict:
    """Keep only short scalar settings; nothing nested, nothing huge."""
    if not isinstance(raw, dict):
        return {}
    kept = {}
    for key, value in list(raw.items())[:_MAX_SETTINGS]:
        if key == "debug_port" or not isinstance(key, str) or len(key) > 60:
            continue
        if isinstance(value, bool) or (isinstance(value, (int, float)) and value == value):
            kept[key] = value
        elif isinstance(value, str) and len(value) <= 200:
            kept[key] = value
    return kept


class CaseStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()

    def list(self) -> list[dict]:
        with self.lock:
            if not self.path.exists():
                return []
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                return []
            return [case for case in data if isinstance(case, dict)] if isinstance(data, list) else []

    def _write(self, cases: list[dict]) -> None:
        atomic_write(self.path, json.dumps(cases, ensure_ascii=False, indent=2, allow_nan=False) + "\n")

    def save(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("場次必須是 JSON 物件")
        page_url = _validated_select_events_url(data.get("page_url"))
        if not page_url:
            raise ValueError("請先讓這個任務的 Chrome 停在秀泰的場次頁，再存場次。")
        raw_show = data.get("showtime") if isinstance(data.get("showtime"), dict) else {}
        showtime = {key: str(raw_show.get(key) or "").strip()[:200] for key in ("option_id", "value", "text")}
        movie_title = str(data.get("movie_title") or "").strip()[:120]
        venue = str(data.get("venue") or "").strip()[:40]
        tickets = str(data.get("tickets") or "").strip()[:20]
        name = str(data.get("name") or "").strip()[:120]
        if name:  # 自訂名稱：只補上電影名
            if movie_title and movie_title not in name:
                name = f"{movie_title} · {name}"[:120]
        else:     # 電影 · 影城 · 時間 · 張數
            when = showtime["text"] or showtime["value"]
            day = re.search(r"[?&]date=\d{4}-(\d{2})-(\d{2})(?:&|$)", page_url)
            if day and when and not re.search(r"\d{1,2}/\d{1,2}", when):
                when = f"{int(day.group(1))}/{int(day.group(2))} {when}"
            short_venue = re.sub(r"秀泰影城$", "", venue) or venue
            name = " · ".join(part for part in (movie_title, short_venue, when, tickets) if part)[:120] or "未命名場次"
        case = {
            "id": uuid.uuid4().hex[:12], "name": name, "created_at": int(time.time()),
            "page_url": page_url, "movie_title": movie_title, "venue": venue, "showtime": showtime,
            "settings": _scalars(data.get("settings")), "timing": _scalars(data.get("timing")),
        }
        with self.lock:
            self._write([case, *self.list()][:MAX_CASES])
        return case

    def delete(self, case_id: str) -> bool:
        with self.lock:
            cases = self.list()
            kept = [case for case in cases if case.get("id") != case_id]
            if len(kept) == len(cases):
                return False
            self._write(kept)
            return True


def store_for(path: Path) -> CaseStore:
    """One store (and one lock) per file, shared by every task's app."""
    resolved = Path(path).resolve()
    with _stores_lock:
        return _stores.setdefault(resolved, CaseStore(resolved))
