"""Normalize console input into an isolated run, following the ShowTimes runtime boundary."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
import math

from ticket_bot.config import AppConfig, EventConfig, SessionConfig, TakeoverConfig, VieShowConfig
from ticket_bot.vieshow_takeover_v3.timing import VieShowTiming, timing_from_settings

def _parse_int(value: object, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_float(value: object, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "takeover", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "legacy", "disabled"}:
        return False
    return default
def _extract_takeover_settings(data: dict) -> dict:
    takeover_config = data.get("takeover_config")
    if not isinstance(takeover_config, dict):
        takeover_config = {}

    def pick(*keys: str, default: object = "") -> object:
        for source in (takeover_config, data):
            if not isinstance(source, dict):
                continue
            for key in keys:
                value = source.get(key)
                if value not in (None, ""):
                    return value
        return default

    mode = str(data.get("mode", "")).strip().lower()
    enabled = _parse_bool(
        pick("enabled", "takeover_enabled", "takeover", default=(mode == "takeover")),
        default=mode == "takeover",
    )
    debug_port = _parse_int(pick("debug_port", "attach_debug_port", "port", default=9222), 9222)
    cdp_url = str(pick("cdp_url", "attach_cdp_url", default="")).strip()
    if not cdp_url and enabled:
        cdp_url = f"http://127.0.0.1:{debug_port}"
    page_url_substring = str(
        pick("page_url_substring", "attach_page_url_substring", default="vscinemas.com.tw")
    ).strip() or "vscinemas.com.tw"

    return {
        "enabled": enabled,
        "mode": mode or ("takeover" if enabled else "run"),
        "debug_port": debug_port,
        "cdp_url": cdp_url,
        "page_url_substring": page_url_substring,
    }


def _apply_takeover_settings(cfg: AppConfig, takeover: dict) -> AppConfig:
    if not takeover.get("enabled"):
        return cfg

    cdp_url = str(takeover.get("cdp_url", "")).strip()
    page_url_substring = str(takeover.get("page_url_substring", "vscinemas.com.tw")).strip()

    cfg.browser.pre_warm = False
    cfg.browser.attach_cdp_url = cdp_url
    cfg.browser.attach_page_url_substring = page_url_substring
    cfg.browser.takeover_from_current_page = True

    cfg.vieshow.takeover = TakeoverConfig(
        enabled=True,
        cdp_url=cdp_url,
        debug_port=_parse_int(takeover.get("debug_port", 9222), 9222),
        page_url_substring=page_url_substring,
    )
    cfg.vieshow.takeover_mode = True
    cfg.vieshow.attach_cdp_url = cdp_url
    cfg.vieshow.attach_page_url_substring = page_url_substring
    return cfg

@dataclass(frozen=True)
class RuntimeSpec:
    config: AppConfig = field(repr=False)
    event: EventConfig
    session: SessionConfig = field(repr=False)
    mode: str
    watch_interval: float
    timing: VieShowTiming = field(default_factory=VieShowTiming)
    # Called with (ticket page URL, {movie, date, time, cinema, showtime_url})
    # the first time a run reaches each ticket page; the console saves a case.
    on_ticket_page: Callable[[str, dict], None] | None = field(default=None, repr=False)


def build_runtime_objects(data: dict, base: AppConfig | None = None) -> RuntimeSpec:
    """Build a fresh per-run config; never mutate the config shared by HTTP requests."""
    if not isinstance(data, dict):
        raise ValueError("設定必須是 JSON 物件")
    cfg = deepcopy(base) if base is not None else AppConfig()
    theater_code = str(data.get("theater_code", "")).strip()
    theater_keyword = str(data.get("theater_keyword", "")).strip()
    movie_keyword = str(data.get("movie_keyword", "")).strip()
    showtime_keyword = str(data.get("showtime_keyword", "")).strip()
    sale_time = str(data.get("sale_time", "")).strip()
    if data.get("sale_time_enabled") is False:
        sale_time = ""
    if not sale_time and data.get("sale_time_enabled") is not False:
        sale_time_date = str(data.get("sale_time_date", "")).strip()
        sale_time_time = str(data.get("sale_time_time", "")).strip()
        if sale_time_date and sale_time_time:
            sale_time = f"{sale_time_date} {sale_time_time}:00"
    ticket_count = _parse_int(data.get("ticket_count", 2), 2)
    ticket_type = str(data.get("ticket_type", "full")).strip() or "full"
    seat_preference = str(data.get("seat_preference", "center")).strip() or "center"
    ishow_email = str(data.get("ishow_email", "")).strip()
    ishow_password = str(data.get("ishow_password", "")).strip()
    mode = str(data.get("mode", "run")).strip() or "run"
    watch_interval = _parse_float(data.get("watch_interval", 5.0), 5.0)
    takeover_config = data.get("takeover_config")
    if not isinstance(takeover_config, dict):
        takeover_config = {}
    selected_showtime_option_id = str(
        data.get("selected_showtime_option_id")
        or takeover_config.get("selected_showtime_option_id", "")
    ).strip()
    selected_showtime_value = str(
        data.get("selected_showtime_value")
        or takeover_config.get("selected_showtime_value", "")
    ).strip()

    takeover = _extract_takeover_settings(data)
    cfg.vieshow = VieShowConfig(
        theater_code=theater_code,
        theater_keyword=theater_keyword,
        movie_keyword=movie_keyword,
        showtime_keyword=showtime_keyword,
        ticket_type=ticket_type,
        seat_preference=seat_preference,
        ishow_email=ishow_email,
        ishow_password=ishow_password,
        auto_login=bool(ishow_email and ishow_password),
        takeover=TakeoverConfig(
            enabled=takeover["enabled"],
            cdp_url=takeover["cdp_url"],
            debug_port=takeover["debug_port"],
            page_url_substring=takeover["page_url_substring"],
        ),
        takeover_mode=takeover["enabled"],
        attach_cdp_url=takeover["cdp_url"],
        attach_page_url_substring=takeover["page_url_substring"],
    )

    if takeover["enabled"]:
        _apply_takeover_settings(cfg, takeover)
    if selected_showtime_value:
        cfg.vieshow.showtime_keyword = selected_showtime_value

    event = EventConfig(
        name=movie_keyword or "VieShow Web UI",
        platform="vieshow",
        url="https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx",
        ticket_count=ticket_count,
        date_keyword=selected_showtime_value or showtime_keyword,
        sale_time=sale_time,
    )
    if selected_showtime_option_id:
        event.presale_code = selected_showtime_option_id

    session = SessionConfig(
        name="web-ui",
        user_data_dir=cfg.browser.user_data_dir,
    )
    if mode not in {"run", "watch", "takeover"}:
        raise ValueError("不支援的執行模式")
    if not 1 <= ticket_count <= 6:
        raise ValueError("票數必須介於 1 到 6 張")
    if not 1 <= takeover["debug_port"] <= 65535:
        raise ValueError("Chrome 連接埠必須介於 1 到 65535")
    if not math.isfinite(watch_interval) or watch_interval <= 0:
        raise ValueError("監看間隔必須大於 0")
    if sale_time:
        formats = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M")
        if not any(_valid_datetime(sale_time, fmt) for fmt in formats):
            raise ValueError("開賣時間格式不正確")
    return RuntimeSpec(cfg, event, session, "takeover" if takeover["enabled"] else mode, watch_interval,
                       timing_from_settings(data))


def _valid_datetime(value: str, fmt: str) -> bool:
    try:
        datetime.strptime(value, fmt)
        return True
    except ValueError:
        return False
