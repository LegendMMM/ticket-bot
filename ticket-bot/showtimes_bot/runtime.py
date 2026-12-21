from __future__ import annotations

from pathlib import Path

import yaml

from ticket_bot.config import (
    AppConfig,
    EventConfig,
    SessionConfig,
    ShowtimesConfig,
    TakeoverConfig,
    normalize_showtimes_seat_anchor,
    normalize_showtimes_seat_selection_mode,
)


SHOWTIMES_TIMING_DEFAULTS = {
    "presale_far_retry_seconds": 1.0,
    "presale_near_retry_seconds": 0.2,
    "presale_rush_retry_seconds": 0.05,
    "seat_release_retry_seconds": 0.2,
    "seat_stale_refresh_seconds": 1.0,
    "event_restore_retry_seconds": 2.0,
    "ticket_status_scan_seconds": 0.2,
    "ticket_next_retry_seconds": 30.0,
    "concessions_next_retry_seconds": 45.0,
    "cdp_recovery_delay_seconds": 1.0,
}
MIN_TIMING_SECONDS = 0.05
MAX_TIMING_SECONDS = 600.0


def as_int(value: object, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def as_seconds(value: object, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = float(default)
    return min(MAX_TIMING_SECONDS, max(MIN_TIMING_SECONDS, parsed))


def default_config_example() -> Path:
    return Path(__file__).resolve().parent / "config.example.yaml"


def ensure_config(path: str | Path) -> Path:
    """Create a missing ShowTimes config from the checked-in example."""
    path = Path(path)
    if path.exists():
        return path
    for example in (path.with_name("config.example.yaml"), default_config_example()):
        if example.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(example.read_bytes())
            return path
    return path


def load_yaml(path: Path) -> dict:
    path = ensure_config(path)
    if not path.exists():
        raise FileNotFoundError(f"Config not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        payload = yaml.safe_load(fh) or {}
    if not isinstance(payload, dict):
        raise ValueError("Config root must be a mapping")
    return payload


def build_runtime_objects(raw: dict) -> tuple[AppConfig, EventConfig, SessionConfig]:
    event_raw = raw.get("event", {}) if isinstance(raw.get("event"), dict) else {}
    showtimes_raw = raw.get("showtimes", {}) if isinstance(raw.get("showtimes"), dict) else {}
    takeover_raw = showtimes_raw.get("takeover", {}) if isinstance(showtimes_raw.get("takeover"), dict) else {}
    session_raw = raw.get("session", {}) if isinstance(raw.get("session"), dict) else {}

    takeover = TakeoverConfig(
        enabled=as_bool(takeover_raw.get("enabled"), True),
        cdp_url=str(takeover_raw.get("cdp_url") or "").strip(),
        debug_port=as_int(takeover_raw.get("debug_port"), 9333),
        page_url_substring=str(takeover_raw.get("page_url_substring") or "showtimes.com.tw/ticketing").strip()
        or "showtimes.com.tw/ticketing",
    )

    showtime_keyword = str(showtimes_raw.get("showtime_keyword") or "").strip()
    timing_values = {
        key: as_seconds(showtimes_raw.get(key), default)
        for key, default in SHOWTIMES_TIMING_DEFAULTS.items()
    }
    legacy_manual_seat_selection = as_bool(
        showtimes_raw.get("manual_seat_selection"),
        True,
    )
    seat_selection_mode = normalize_showtimes_seat_selection_mode(
        showtimes_raw.get("seat_selection_mode"),
        legacy_manual=legacy_manual_seat_selection,
    )
    seat_anchor = normalize_showtimes_seat_anchor(
        showtimes_raw.get("seat_anchor"),
        required=seat_selection_mode == "center_anchor",
    )
    showtimes = ShowtimesConfig(
        showtime_keyword=showtime_keyword,
        ticket_type=str(showtimes_raw.get("ticket_type") or "full").strip() or "full",
        manual_seat_selection=seat_selection_mode == "manual",
        seat_selection_mode=seat_selection_mode,
        seat_anchor=seat_anchor,
        skip_concessions=as_bool(showtimes_raw.get("skip_concessions"), True),
        **timing_values,
        takeover=takeover,
        takeover_mode=bool(takeover.enabled),
        attach_cdp_url=takeover.resolved_cdp_url(),
        attach_page_url_substring=takeover.page_url_substring,
    )

    event_date_keyword = str(event_raw.get("date_keyword") or "").strip()
    event = EventConfig(
        name=str(event_raw.get("name") or "ShowTimes Takeover").strip() or "ShowTimes Takeover",
        platform="showtimes",
        url=str(event_raw.get("url") or "https://www.showtimes.com.tw/ticketing").strip()
        or "https://www.showtimes.com.tw/ticketing",
        ticket_count=max(1, as_int(event_raw.get("ticket_count"), 2)),
        date_keyword=event_date_keyword or showtime_keyword,
        sale_time=str(event_raw.get("sale_time") or "").strip(),
        presale_code=str(event_raw.get("presale_code") or "").strip(),
    )

    session = SessionConfig(
        name=str(session_raw.get("name") or "showtimes-standalone").strip() or "showtimes-standalone",
        user_data_dir=(
            str(session_raw.get("user_data_dir") or "./showtimes_bot/chrome_profile").strip()
            or "./showtimes_bot/chrome_profile"
        ),
        proxy_server=str(session_raw.get("proxy_server") or "").strip(),
        cookie_file=str(session_raw.get("cookie_file") or "").strip(),
    )

    cfg = AppConfig(showtimes=showtimes, sessions=[session])
    cfg.browser.takeover_from_current_page = True
    cfg.browser.attach_cdp_url = takeover.resolved_cdp_url()
    cfg.browser.attach_page_url_substring = takeover.page_url_substring
    return cfg, event, session


def apply_overrides(
    cfg: AppConfig,
    event: EventConfig,
    *,
    debug_port: int | None = None,
    page_url_substring: str | None = None,
    showtime_keyword: str | None = None,
    ticket_count: int | None = None,
    ticket_type: str | None = None,
    seat_selection_mode: str | None = None,
    seat_anchor: str | None = None,
    manual_seat_selection: bool | None = None,
    skip_concessions: bool | None = None,
    sale_time: str | None = None,
    presale_code: str | None = None,
    timing_overrides: dict[str, object] | None = None,
) -> None:
    if debug_port is not None:
        cfg.showtimes.takeover.debug_port = int(debug_port)
        cfg.showtimes.takeover.cdp_url = ""

    if page_url_substring is not None:
        cfg.showtimes.takeover.page_url_substring = str(page_url_substring).strip() or "showtimes.com.tw/ticketing"

    if showtime_keyword is not None:
        cfg.showtimes.showtime_keyword = str(showtime_keyword).strip()
        if cfg.showtimes.showtime_keyword:
            event.date_keyword = cfg.showtimes.showtime_keyword

    if ticket_count is not None:
        event.ticket_count = max(1, int(ticket_count))

    if ticket_type is not None and str(ticket_type).strip():
        cfg.showtimes.ticket_type = str(ticket_type).strip()

    if seat_selection_mode is not None:
        mode = normalize_showtimes_seat_selection_mode(seat_selection_mode)
        cfg.showtimes.seat_selection_mode = mode
        cfg.showtimes.manual_seat_selection = mode == "manual"
    elif manual_seat_selection is not None:
        cfg.showtimes.manual_seat_selection = bool(manual_seat_selection)
        cfg.showtimes.seat_selection_mode = (
            "manual" if cfg.showtimes.manual_seat_selection else "center_auto"
        )

    if seat_anchor is not None:
        cfg.showtimes.seat_anchor = normalize_showtimes_seat_anchor(seat_anchor)

    if cfg.showtimes.seat_selection_mode == "center_anchor":
        cfg.showtimes.seat_anchor = normalize_showtimes_seat_anchor(
            cfg.showtimes.seat_anchor,
            required=True,
        )

    if skip_concessions is not None:
        cfg.showtimes.skip_concessions = bool(skip_concessions)

    if sale_time is not None:
        event.sale_time = str(sale_time).strip()

    if presale_code is not None:
        event.presale_code = str(presale_code).strip()

    for key, default in SHOWTIMES_TIMING_DEFAULTS.items():
        if timing_overrides is not None and key in timing_overrides:
            setattr(cfg.showtimes, key, as_seconds(timing_overrides[key], default))

    cfg.showtimes.takeover.enabled = True
    cfg.showtimes.takeover_mode = True
    cfg.showtimes.attach_cdp_url = cfg.showtimes.takeover.resolved_cdp_url()
    cfg.showtimes.attach_page_url_substring = cfg.showtimes.takeover.page_url_substring
    cfg.browser.takeover_from_current_page = True
    cfg.browser.attach_cdp_url = cfg.showtimes.attach_cdp_url
    cfg.browser.attach_page_url_substring = cfg.showtimes.attach_page_url_substring
