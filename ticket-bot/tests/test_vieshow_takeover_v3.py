from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from ticket_bot.config import AppConfig, EventConfig, SessionConfig
from ticket_bot.browser.cdp_takeover import CDPError
import ticket_bot.vieshow_takeover_v3.flow as flow_module
from ticket_bot.vieshow_takeover_v3.flow import VieShowTakeoverV3, read_showtime_options


def _make_bot() -> VieShowTakeoverV3:
    cfg = AppConfig()
    cfg.vieshow.takeover.enabled = True
    cfg.vieshow.takeover.cdp_url = "http://127.0.0.1:9222"
    cfg.vieshow.takeover.page_url_substring = "vscinemas.com.tw"
    event = EventConfig(
        name="VieShow",
        platform="vieshow",
        url="https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx",
        ticket_count=2,
    )
    return VieShowTakeoverV3(cfg, event, session=SessionConfig())


@pytest.mark.asyncio
async def test_alert_only_showtime_is_retried_without_clicking(monkeypatch):
    bot = _make_bot()
    bot.config.vieshow.showtime_keyword = "20:20"

    async def read(_):
        return [{"text": "20:20", "x": 200, "y": 620, "unavailable": True}]

    async def no_click(*args):
        pytest.fail("Sold-out alert links must not be clicked repeatedly")

    monkeypatch.setattr(bot.cdp, "evaluate", read)
    monkeypatch.setattr(bot, "_move_and_click", no_click)
    assert await bot._click_showtime() is False


@pytest.mark.asyncio
async def test_showtime_becomes_clickable_after_inventory_refresh(monkeypatch):
    bot = _make_bot()
    bot.config.vieshow.showtime_keyword = "20:20"
    unavailable = True
    clicks = []

    async def read(_):
        return [{"text": "20:20", "x": 200, "y": 620, "unavailable": unavailable}]

    async def click(*args):
        clicks.append(args)

    monkeypatch.setattr(bot.cdp, "evaluate", read)
    monkeypatch.setattr(bot, "_move_and_click", click)
    assert await bot._click_showtime() is False
    unavailable = False
    assert await bot._click_showtime() is True
    assert clicks == [(200.0, 620.0, "")]


@pytest.mark.asyncio
async def test_fast_click_keeps_real_press_release_without_shared_delays(monkeypatch):
    bot = _make_bot()
    events = []

    async def dispatch(kind, x, y, **kwargs):
        events.append((kind, x, y))

    async def sleep(seconds):
        events.append(("sleep", seconds))

    monkeypatch.setattr(bot.cdp, "dispatch_mouse_event", dispatch)
    monkeypatch.setattr(flow_module.asyncio, "sleep", sleep)
    await bot._move_and_click(120, 240)
    assert events == [
        ("mouseMoved", 120, 240), ("mousePressed", 120, 240),
        ("sleep", 0.03), ("mouseReleased", 120, 240),
    ]


@pytest.mark.asyncio
async def test_ready_page_returns_snapshot_without_sleep(monkeypatch):
    bot = _make_bot()
    info = {"state": "order_confirm", "readyState": "complete", "hasBusyOverlay": False}

    async def read():
        return info

    async def no_sleep(seconds):
        pytest.fail("Ready pages must not incur a fixed delay")

    monkeypatch.setattr(bot, "_read_state", read)
    monkeypatch.setattr(flow_module.asyncio, "sleep", no_sleep)
    assert await bot._wait_page_ready() is info


@pytest.mark.asyncio
async def test_state_machine_reuses_ready_snapshot(monkeypatch):
    bot = _make_bot()

    async def ready(timeout):
        return {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"}

    async def no_read():
        pytest.fail("Do not make a second CDP request for the same ready page")

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_read_state", no_read)
    assert await bot._run_state_machine() is True


@pytest.mark.asyncio
async def test_read_showtime_options_connects_and_returns(monkeypatch):
    calls: list[str] = []

    class FakeCDP:
        async def connect(self, cdp_url: str, page_url_substring: str):
            calls.append(f"connect:{cdp_url}:{page_url_substring}")
            return None

        async def evaluate(self, _expr: str):
            calls.append("evaluate")
            return [{"optionId": "0", "text": "16:40"}]

        async def close(self):
            calls.append("close")
            return None

    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.CDPTakeoverEngine", FakeCDP)
    result = await read_showtime_options(cdp_url="http://127.0.0.1:9222", page_url_substring="ticket.aspx")

    assert result == [{"optionId": "0", "text": "16:40"}]
    assert calls == [
        "connect:http://127.0.0.1:9222:ticket.aspx",
        "evaluate",
        "close",
    ]


def test_state_from_url_prioritizes_ticket_page():
    bot = _make_bot()
    state = bot._state_from_url(
        "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=35|NL&movie=HO00017160",
        "seat_selection",
    )
    assert state == "ticket_showtime"


def test_state_from_url_maps_booking_unknown_to_booking_option():
    bot = _make_bot()
    state = bot._state_from_url(
        "https://www.vscinemas.com.tw/vsTicketing/ticketing/booking.aspx?cinemacode=2&txtSessionId=1152526",
        "booking_unknown",
    )
    assert state == "booking_option"


def test_state_from_url_maps_production_vieshowticket_paths():
    # Regression: ISSUE-001 - production uses VieShowTicketT2, not LiveTicketT2.
    # Found by /qa on 2026-07-15.
    # Report: .gstack/qa-reports/qa-report-vieshow-2026-07-15.md
    bot = _make_bot()

    assert bot._state_from_url(
        "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on&cinemacode=1",
        "seat_selection",
    ) == "ticket_type"
    assert bot._state_from_url(
        "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats",
        "ticket_type",
    ) == "seat_selection"
    assert bot._state_from_url(
        "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm",
        "ticket_type",
    ) == "order_confirm"


def test_order_confirm_wins_over_login_form():
    # Regression: guests see an iShow login form on OrderConfirm; seats are
    # already held there, so it must be the success hand-off, not login_required.
    bot = _make_bot()

    assert bot._state_from_url(
        "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm",
        "login_required",
    ) == "order_confirm"
    assert bot._state_from_url(
        "https://sales.vscinemas.com.tw/Member/Login",
        "login_required",
    ) == "login_required"


@pytest.mark.asyncio
async def test_order_confirm_with_login_form_succeeds_without_logging_in(monkeypatch):
    bot = _make_bot()
    bot.config.vieshow.auto_login = True
    bot.config.vieshow.ishow_email = "user@example.com"
    bot.config.vieshow.ishow_password = "PRIVATE_SENTINEL"

    async def ready(timeout):
        return {"state": "login_required", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"}

    async def no_login():
        pytest.fail("Must not submit a login form on the OrderConfirm (payment) page")

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_login_ishow", no_login)
    assert await bot._run_state_machine() is True
    assert bot.last_success_info == "已保留座位，請登入後付款"
    assert bot.notification_details.startswith("已保留座位，請登入後付款")


@pytest.mark.asyncio
async def test_continue_is_not_reclicked_while_page_is_navigating(monkeypatch):
    # Regression: the ticket page used to click "continue" ~20 times in 2.5s.
    bot = _make_bot()
    ticket = {"state": "ticket_type", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on"}
    states = iter([ticket] * 30 + [{"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"}])
    clicks: list[str] = []
    bot._ticket_qty_ready = True  # noqa: SLF001

    async def ready(timeout):
        return next(states)

    async def click():
        clicks.append("continue")
        return True

    async def no_popup():
        return False

    async def fake_sleep(_value):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_click_primary_continue", click)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", no_popup)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    assert await bot._run_state_machine() is True
    assert clicks == ["continue"]


@pytest.mark.asyncio
async def test_continue_waits_while_navigating_and_retries_fast_when_nothing_happened(monkeypatch):
    bot = _make_bot()
    url = "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats"
    bot._current_url = url  # noqa: SLF001
    now = [100.0]
    nav = ["idle"]
    timing = bot.timing

    class FakeLoop:
        def time(self):
            return now[0]

    async def click():
        return True

    async def arm():
        return "t1"

    async def navigation_state(token, since=None):
        return nav[0]

    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: FakeLoop())
    monkeypatch.setattr(bot, "_click_primary_continue", click)
    monkeypatch.setattr(bot, "_arm_navigation_probe", arm)
    monkeypatch.setattr(bot, "_navigation_state", navigation_state)

    assert await bot._click_continue_tracked() is True
    # Nothing happened yet: hold briefly, then allow a quick re-click.
    now[0] += timing.continue_no_nav / 2
    assert await bot._continue_pending(url) is True
    now[0] += timing.continue_no_nav
    assert await bot._continue_pending(url) is False
    # The page is unloading / posting back: keep waiting up to the max wait.
    nav[0] = "busy"
    assert await bot._continue_pending(url) is True
    assert await bot._continue_pending(url, {"hasBusyOverlay": True}) is True
    now[0] = 100.0 + timing.continue_max_wait + 0.01
    assert await bot._continue_pending(url) is False
    # A new document already loaded: never block.
    now[0] = 100.0 + 0.1
    nav[0] = "new"
    assert await bot._continue_pending(url) is False
    # No click cap by default; an explicit cap still stops clicks.
    nav[0] = "busy"
    for _ in range(50):
        assert await bot._click_continue_tracked() is True
    monkeypatch.setattr(flow_module, "CONTINUE_MAX_CLICKS_PER_PAGE", 5)
    assert await bot._continue_pending(url) is True
    assert await bot._continue_pending("https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm") is False


@pytest.mark.asyncio
async def test_login_required_without_credentials_is_not_success():
    bot = _make_bot()

    assert await bot._login_ishow() is False


@pytest.mark.asyncio
async def test_login_ishow_submits_configured_credentials():
    bot = _make_bot()
    bot.config.vieshow.auto_login = True
    bot.config.vieshow.ishow_email = "member@example.com"
    bot.config.vieshow.ishow_password = "test-password"
    expressions = []

    async def fake_evaluate(expression: str):
        expressions.append(expression)
        return {"submitted": True}

    bot.cdp.evaluate = fake_evaluate

    assert await bot._login_ishow() is True
    assert "member@example.com" in expressions[0]


@pytest.mark.asyncio
async def test_booking_option_branch_forces_rules_flow_when_checkbox_present(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {
                "state": "booking_option",
                "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/booking.aspx?cinemacode=2&txtSessionId=1",
            },
            {
                "state": "order_confirm",
                "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm",
            },
        ]
    )
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.8):
        events.append(f"ready:{timeout}")
        return None

    async def fake_read_state():
        return next(states)

    async def fake_has_rules_checkbox():
        events.append("has_rules")
        return True

    async def fake_click_rules_agree():
        events.append("rules_agree")
        return True

    async def fake_click_rules_continue():
        events.append("rules_continue")
        return True

    async def fake_close_dialog():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_has_rules_checkbox", fake_has_rules_checkbox)
    monkeypatch.setattr(bot, "_click_rules_agree", fake_click_rules_agree)
    monkeypatch.setattr(bot, "_click_rules_continue", fake_click_rules_continue)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_close_dialog)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()
    assert result is True
    assert "has_rules" in events
    assert "rules_agree" in events
    assert "rules_continue" in events


@pytest.mark.asyncio
async def test_wait_for_sale_window_waits_before_target(monkeypatch):
    bot = _make_bot()
    future = datetime.now() + timedelta(seconds=10)
    bot._sale_time_dt = future  # noqa: SLF001
    sleeps: list[float] = []
    reloads = []

    async def fake_send(method, params):
        reloads.append(method)

    async def fake_sleep(value: float):
        sleeps.append(value)
        return None

    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    ready = await bot._wait_for_sale_window()

    assert ready is False
    assert sleeps
    assert reloads == ["Page.reload"]
    await bot._wait_for_sale_window()
    assert reloads == ["Page.reload"]


@pytest.mark.asyncio
async def test_sale_open_refreshes_once_even_after_recent_presale_refresh(monkeypatch):
    bot = _make_bot()
    bot._sale_time_dt = datetime.now() - timedelta(seconds=1)
    bot._next_presale_refresh = float("inf")
    calls = []

    async def fake_send(method, params):
        calls.append((method, params))

    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    assert await bot._wait_for_sale_window() is False
    assert await bot._wait_for_sale_window() is True
    assert calls == [("Page.reload", {"ignoreCache": False})]


@pytest.mark.asyncio
async def test_select_general_full_ticket_count_prefers_full_in_general(monkeypatch):
    bot = _make_bot()
    bot.event.ticket_count = 2
    calls: list[str] = []

    async def fake_click_button(include_keywords, **_kwargs):
        calls.append(f"click:{include_keywords[0]}")
        return True

    async def fake_evaluate(expr: str):
        if "document.querySelectorAll(\"select\")" in expr:
            return [
                {
                    "domIndex": 0,
                    "rowText": "優待票",
                    "label": "一般票種 優待票",
                    "visible": True,
                    "selectedIndex": 0,
                    "options": [
                        {"index": 0, "text": "0", "value": "0"},
                        {"index": 1, "text": "1", "value": "1"},
                    ],
                },
                {
                    "domIndex": 1,
                    "rowText": "全票",
                    "label": "一般票種 全票",
                    "visible": True,
                    "selectedIndex": 0,
                    "options": [
                        {"index": 0, "text": "0", "value": "0"},
                        {"index": 1, "text": "1", "value": "1"},
                        {"index": 2, "text": "2", "value": "2"},
                    ],
                },
            ]
        return False

    async def fake_set_select_index(dom_index: int, target_index: int):
        calls.append(f"set:{dom_index}:{target_index}")
        return True

    monkeypatch.setattr(bot, "_click_button", fake_click_button)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_set_select_index", fake_set_select_index)

    result = await bot._select_general_full_ticket_count()

    assert result is True
    assert "set:1:2" in calls


@pytest.mark.asyncio
async def test_select_general_full_ticket_count_handles_promotional_selects_before_full_ticket(monkeypatch):
    # Regression: ISSUE-002 - production can put 20+ promotional selects before full ticket.
    # Found by /qa on 2026-07-15.
    # Report: .gstack/qa-reports/qa-report-vieshow-2026-07-15.md
    bot = _make_bot()
    bot.event.ticket_count = 1
    calls: list[str] = []

    promotional = [
        {
            "domIndex": index,
            "rowText": f"優惠套票 {index}",
            "label": f"優惠套票 {index}",
            "visible": True,
            "selectedIndex": 0,
            "options": [
                {"index": 0, "text": "0", "value": "0"},
                {"index": 1, "text": "1", "value": "1"},
            ],
        }
        for index in range(20)
    ]
    full_ticket = {
        "domIndex": 20,
        "rowText": "全票 $300",
        "label": "全票 $300",
        "visible": False,
        "selectedIndex": 0,
        "options": [
            {"index": 0, "text": "0", "value": "0"},
            {"index": 1, "text": "1", "value": "1"},
        ],
    }

    async def fake_click_button(_include_keywords, **_kwargs):
        return True

    async def fake_evaluate(expr: str):
        if "document.querySelectorAll(\"select\")" in expr:
            return [*promotional, full_ticket]
        return False

    async def fake_set_select_index(dom_index: int, target_index: int):
        calls.append(f"set:{dom_index}:{target_index}")
        return True

    monkeypatch.setattr(bot, "_click_button", fake_click_button)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_set_select_index", fake_set_select_index)

    result = await bot._select_general_full_ticket_count()

    assert result is True
    assert calls == ["set:20:1"]


@pytest.mark.asyncio
async def test_run_state_machine_ticket_to_order_confirm(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "ticket_showtime", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"},
            {"state": "booking_option", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/booking.aspx"},
            {"state": "booking_rules", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/booking.aspx"},
            {"state": "ticket_type", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/?agree=on"},
            {"state": "seat_selection", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/SelectSeats"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.8):
        events.append(f"ready:{timeout}")
        return None

    async def fake_read_state():
        return next(states)

    async def fake_wait_for_sale_window():
        events.append("sale_window")
        return True

    async def fake_click_showtime():
        events.append("showtime")
        return True

    async def fake_click_booking_option():
        events.append("booking_option")
        return True

    async def fake_has_rules_checkbox():
        return False

    async def fake_click_rules_agree():
        events.append("rules_agree")
        return True

    async def fake_click_rules_continue():
        events.append("rules_continue")
        return True

    async def fake_select_full_ticket_count():
        events.append("ticket_count")
        return True

    async def fake_click_primary_continue():
        events.append("primary_continue")
        return True

    async def fake_read_seat_inventory():
        return {"ready": True, "seatCount": 10, "availableCount": 0, "selectedCount": 2, "soldCount": 8}

    async def fake_click_no_seat_ok_if_present():
        return False

    async def fake_close_dialog():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_wait_for_sale_window)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr(bot, "_click_booking_option_top", fake_click_booking_option)
    monkeypatch.setattr(bot, "_has_rules_checkbox", fake_has_rules_checkbox)
    monkeypatch.setattr(bot, "_click_rules_agree", fake_click_rules_agree)
    monkeypatch.setattr(bot, "_click_rules_continue", fake_click_rules_continue)
    monkeypatch.setattr(bot, "_select_general_full_ticket_count", fake_select_full_ticket_count)
    monkeypatch.setattr(bot, "_click_primary_continue", fake_click_primary_continue)
    monkeypatch.setattr(bot, "_read_seat_inventory", fake_read_seat_inventory)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_close_dialog)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert "showtime" in events
    assert "booking_option" in events
    assert "rules_agree" in events
    assert "rules_continue" in events
    assert "ticket_count" in events
    assert "primary_continue" in events


@pytest.mark.asyncio
async def test_click_primary_continue_uses_js_fallback(monkeypatch):
    bot = _make_bot()

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_PRIMARY_CONTINUE_BUTTON_JS:
            return None
        if expr == flow_module.CLICK_PRIMARY_CONTINUE_JS:
            return True
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    result = await bot._click_primary_continue()
    assert result is True


@pytest.mark.asyncio
async def test_read_seat_inventory_uses_vieshow_data_attributes(monkeypatch):
    bot = _make_bot()

    async def fake_evaluate(expr: str):
        assert expr == flow_module.READ_SEAT_INVENTORY_JS
        return {
            "ready": True,
            "seatCount": 397,
            "availableCount": 3,
            "selectedCount": 1,
            "soldCount": 387,
            "availableSeats": [{"id": "G-15", "row": "G", "col": "15", "x": 500, "y": 700}],
        }

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._read_seat_inventory() == {
        "ready": True,
        "seatCount": 397,
        "availableCount": 3,
        "selectedCount": 1,
        "selectedSeats": [],
        "soldCount": 387,
        "availableSeats": [{"id": "G-15", "row": "G", "col": "15", "x": 500, "y": 700}],
    }


@pytest.mark.asyncio
async def test_select_available_seat_prefers_map_center(monkeypatch):
    bot = _make_bot()
    clicks: list[tuple[float, float]] = []

    async def fake_move_and_click(x: float, y: float, path: str = ""):
        clicks.append((x, y))

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_move_and_click", fake_move_and_click)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._select_available_seats(
        {
            "availableSeats": [
                {"id": "G-10", "row": "G", "col": "10", "x": 100, "y": 600},
                {"id": "G-11", "row": "G", "col": "11", "x": 125, "y": 600},
                {"id": "G-12", "row": "G", "col": "12", "x": 150, "y": 600},
            ]
        },
        1,
    )

    assert result is True
    assert clicks == [(125.0, 600.0)]


@pytest.mark.asyncio
async def test_reload_seat_page_uses_post_safe_browser_reload(monkeypatch):
    bot = _make_bot()
    events: list[str] = []

    async def fake_send(method: str, params: dict | None = None):
        events.append(f"send:{method}:{params}")
        return {}

    async def fake_sleep(value: float):
        events.append(f"sleep:{value}")

    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    await bot._reload_seat_page()

    assert events == ["send:Page.reload:{'ignoreCache': False}", f"sleep:{flow_module.SHOWTIME_RETRY_DELAY_SECONDS}"]


@pytest.mark.asyncio
async def test_click_no_seat_ok_if_present(monkeypatch):
    bot = _make_bot()
    events: list[str] = []

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_NO_SEAT_OK_BUTTON_JS:
            return {"x": 500, "y": 520}
        return None

    async def fake_move_and_click(x: float, y: float, path: str = ""):
        events.append(f"click:{x}:{y}")
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_move_and_click", fake_move_and_click)

    result = await bot._click_no_seat_ok_if_present()
    assert result is True
    assert events == ["click:500.0:520.0"]


@pytest.mark.parametrize(
    "marker",
    [
        r"\u5ea7\u4f4d\u5df2\u6eff",  # 座位已滿
        r"\u5df2\u6eff\u5ea7",  # 已滿座
        "sold out",
    ],
)
def test_no_seat_popup_recognizes_sold_out_copy(marker: str):
    assert marker in flow_module.READ_NO_SEAT_OK_BUTTON_JS


@pytest.mark.asyncio
async def test_run_reloads_and_retries_after_cdp_timeout(monkeypatch):
    bot = _make_bot()
    events: list[str] = []
    attempts = 0

    class Target:
        url = "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"

    async def fake_connect(*, cdp_url: str, page_url_substring: str):
        events.append(f"connect:{cdp_url}:{page_url_substring}")
        return Target()

    async def fake_send(method: str, params: dict | None = None):
        events.append(f"send:{method}:{params}")
        return {}

    async def fake_run_state_machine():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise CDPError("CDP command timed out: Runtime.evaluate")
        return True

    async def fake_sleep(value: float):
        events.append(f"sleep:{value}")

    monkeypatch.setattr(bot.cdp, "connect", fake_connect)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr(bot, "_run_state_machine", fake_run_state_machine)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot.run()

    assert result is True
    assert attempts == 2
    assert any(event.startswith("send:Page.reload:") for event in events)


@pytest.mark.asyncio
async def test_ticket_showtime_uses_retry_delay(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "ticket_showtime", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"},
        ]
    )
    sleeps: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def fake_wait_for_sale_window():
        return True

    async def fake_click_showtime():
        return True

    async def fake_close_dialog():
        return False

    async def fake_click_no_seat_ok_if_present():
        return False

    async def fake_sleep(value: float):
        sleeps.append(value)

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_wait_for_sale_window)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_close_dialog)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    waits: list[float] = []

    async def fake_wait_navigation(token, start_timeout, since=None):
        waits.append(start_timeout)
        return True

    monkeypatch.setattr(bot, "_wait_navigation", fake_wait_navigation)
    result = await bot._run_state_machine()

    assert result is True
    # After a successful click it waits for the page to start leaving, not a fixed delay.
    assert waits == [bot.timing.after_showtime_click]
    assert flow_module.SHOWTIME_RETRY_DELAY_SECONDS not in sleeps


@pytest.mark.asyncio
async def test_ticket_showtime_closes_no_seat_popup_before_clicking_again(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "ticket_showtime", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"},
            {"state": "ticket_showtime", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []
    popup_results = iter([True, False])

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def fake_wait_for_sale_window():
        return True

    async def fake_click_no_seat_ok_if_present():
        result = next(popup_results)
        events.append("popup_ok" if result else "popup_clear")
        return result

    async def fake_click_showtime():
        events.append("showtime")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_wait_for_sale_window)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert events == ["popup_ok", "popup_clear", "showtime"]


@pytest.mark.asyncio
async def test_seat_selection_closes_no_seat_popup_before_continue(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "seat_selection", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def fake_click_no_seat_ok_if_present():
        events.append("popup_ok")
        return True

    async def fake_click_primary_continue():
        events.append("continue")
        return True

    async def fake_reload_seat_page():
        events.append("reload")

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr(bot, "_click_primary_continue", fake_click_primary_continue)
    monkeypatch.setattr(bot, "_reload_seat_page", fake_reload_seat_page)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert events == ["popup_ok", "reload"]


@pytest.mark.asyncio
async def test_seat_selection_reloads_sold_out_map_without_clicking_continue(monkeypatch):
    """Regression: an all-sold VieShow map must never submit btnCheckOut."""

    bot = _make_bot()
    states = iter(
        [
            {"state": "seat_selection", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/SelectSeats"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def fake_read_seat_inventory():
        events.append("inventory")
        return {"ready": True, "seatCount": 397, "availableCount": 0, "selectedCount": 0, "soldCount": 391}

    async def fake_reload_seat_page():
        events.append("reload")

    async def fake_click_no_seat_ok_if_present():
        return False

    async def fake_click_primary_continue():
        events.append("continue")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_read_seat_inventory", fake_read_seat_inventory, raising=False)
    monkeypatch.setattr(bot, "_reload_seat_page", fake_reload_seat_page, raising=False)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr(bot, "_click_primary_continue", fake_click_primary_continue)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert events == ["inventory", "reload"]


@pytest.mark.asyncio
async def test_ticket_type_handles_no_seat_popup_before_continue(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "ticket_type", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/?agree=on"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        events.append(f"ready:{timeout}")
        return None

    async def fake_read_state():
        return next(states)

    async def fake_click_no_seat_ok_if_present():
        events.append("popup_ok")
        return True

    async def fake_select_full_ticket_count():
        events.append("ticket_count")
        return True

    async def fake_click_primary_continue():
        events.append("primary_continue")
        return True

    async def fake_close_dialog():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr(bot, "_select_general_full_ticket_count", fake_select_full_ticket_count)
    monkeypatch.setattr(bot, "_click_primary_continue", fake_click_primary_continue)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_close_dialog)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert "popup_ok" in events
    assert "ticket_count" not in events
    assert "primary_continue" not in events


@pytest.mark.asyncio
async def test_ticket_type_skips_reselect_when_ready(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "ticket_type", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/?agree=on"},
            {"state": "ticket_type", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/?agree=on"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        events.append(f"ready:{timeout}")
        return None

    async def fake_read_state():
        return next(states)

    async def fake_select_full_ticket_count():
        events.append("ticket_count")
        bot._ticket_qty_ready = True  # noqa: SLF001
        return True

    async def fake_click_primary_continue():
        events.append("primary_continue")
        return True

    async def fake_click_no_seat_ok_if_present():
        return False

    async def fake_close_dialog():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_select_general_full_ticket_count", fake_select_full_ticket_count)
    monkeypatch.setattr(bot, "_click_primary_continue", fake_click_primary_continue)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_click_no_seat_ok_if_present)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_close_dialog)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert events.count("ticket_count") == 1


@pytest.mark.asyncio
async def test_quantity_settle_waits_for_the_request_the_change_started():
    bot = _make_bot()
    loop = asyncio.get_running_loop()
    since = loop.time()
    bot._inflight["old-long-poll"] = since - 5.0  # noqa: SLF001 - must not hold us up
    bot._inflight["recalc"] = since + 0.01  # noqa: SLF001
    reads: list[int] = []

    async def fake_read_state():
        reads.append(1)
        return {"hasBusyOverlay": False}

    bot._read_state = fake_read_state  # type: ignore[method-assign]

    async def finish_request():
        await asyncio.sleep(0.15)
        bot._inflight.pop("recalc", None)  # noqa: SLF001

    finisher = asyncio.create_task(finish_request())
    waited = await bot._settle_after_change(since)  # noqa: SLF001
    await finisher

    assert 0.12 <= waited < 0.5
    assert reads  # checked the overlay only once the request was done


@pytest.mark.asyncio
async def test_settle_talks_to_chrome_so_the_finished_event_is_delivered():
    # The CDP connection only reads events while a command is in flight: if
    # the wait never sends one, "request finished" never arrives and the wait
    # always ran into its 1 s cap. Here the event comes with the next command.
    bot = _make_bot()
    since = asyncio.get_running_loop().time()
    bot._inflight["recalc"] = since + 0.01  # noqa: SLF001

    async def read_state_delivering_events():
        bot._on_cdp_event({"method": "Network.loadingFinished", "params": {"requestId": "recalc"}})  # noqa: SLF001
        return {"hasBusyOverlay": False}

    bot._read_state = read_state_delivering_events  # type: ignore[method-assign]
    waited = await bot._settle_after_change(since)  # noqa: SLF001
    assert waited < 0.2


@pytest.mark.asyncio
async def test_quantity_settle_is_quick_when_page_does_nothing():
    bot = _make_bot()

    async def fake_read_state():
        return {"hasBusyOverlay": False}

    bot._read_state = fake_read_state  # type: ignore[method-assign]
    waited = await bot._settle_after_change(asyncio.get_running_loop().time())  # noqa: SLF001
    assert waited < 0.15


@pytest.mark.asyncio
async def test_quantity_settle_never_waits_past_the_cap():
    bot = _make_bot()

    async def fake_read_state():
        return {"hasBusyOverlay": True}  # overlay that never clears

    bot._read_state = fake_read_state  # type: ignore[method-assign]
    waited = await bot._settle_after_change(asyncio.get_running_loop().time())  # noqa: SLF001
    assert waited < flow_module.CHANGE_SETTLE_MAX_SECONDS + 0.2


@pytest.mark.asyncio
async def test_ticket_type_settles_after_fresh_quantity_then_continues(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "ticket_type", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/?agree=on"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"},
        ]
    )
    events: list[str] = []
    reports: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def fake_select_full_ticket_count():
        events.append("ticket_count")
        bot._ticket_qty_ready = True  # noqa: SLF001
        bot._qty_changed_at = asyncio.get_running_loop().time()  # noqa: SLF001
        return True

    async def fake_settle(since: float):
        events.append("settle")
        return 0.1

    async def fake_click_primary_continue():
        events.append("primary_continue")
        return True

    async def fake_false():
        return False

    async def fake_arm():
        return ""

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_select_general_full_ticket_count", fake_select_full_ticket_count)
    monkeypatch.setattr(bot, "_settle_after_change", fake_settle)
    monkeypatch.setattr(bot, "_click_primary_continue", fake_click_primary_continue)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_false)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_false)
    monkeypatch.setattr(bot, "_arm_navigation_probe", fake_arm)
    monkeypatch.setattr(bot, "_report", reports.append)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert events == ["ticket_count", "settle", "primary_continue"]
    assert any(line.startswith("⏱ 選數量 → 按繼續") for line in reports)
    assert any("最後一次按繼續後" in line for line in reports)
    assert bot._qty_changed_at is None  # noqa: SLF001 - a later re-press does not settle again


def _patch_continue_spies(monkeypatch, bot, events: list[str]) -> list[str]:
    reports: list[str] = []

    async def fake_settle(since: float):
        events.append("settle")
        return 0.05

    async def fake_click_continue_tracked(**_options):
        events.append("continue")
        return True

    async def fake_evaluate(_expr: str):
        return True

    monkeypatch.setattr(bot, "_settle_after_change", fake_settle)
    monkeypatch.setattr(bot, "_click_continue_tracked", fake_click_continue_tracked)
    monkeypatch.setattr(bot, "_report", reports.append)
    bot.cdp = type("FakeCDP", (), {"evaluate": staticmethod(fake_evaluate)})()
    return reports


@pytest.mark.asyncio
async def test_rules_continue_settles_after_a_fresh_tick(monkeypatch):
    bot = _make_bot()
    events: list[str] = []
    reports = _patch_continue_spies(monkeypatch, bot, events)
    bot._rules_ticked_at = asyncio.get_running_loop().time()  # noqa: SLF001

    assert await bot._click_rules_continue() is True  # noqa: SLF001
    assert events == ["settle", "continue"]
    assert any(line.startswith("⏱ 勾規定 → 按繼續") for line in reports)
    assert bot._rules_ticked_at is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_rules_continue_does_not_wait_when_box_was_already_ticked(monkeypatch):
    bot = _make_bot()
    events: list[str] = []
    reports = _patch_continue_spies(monkeypatch, bot, events)

    assert await bot._click_rules_continue() is True  # noqa: SLF001
    assert events == ["continue"]
    assert not any(line.startswith("⏱") for line in reports)


@pytest.mark.asyncio
async def test_seat_page_settles_after_picking_seats_then_continues(monkeypatch):
    bot = _make_bot()
    bot.event.ticket_count = 2
    events: list[str] = []
    reports = _patch_continue_spies(monkeypatch, bot, events)
    states = iter(
        [
            {"state": "seat_selection", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats"},
            {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"},
        ]
    )
    inventories = iter(
        [
            {"ready": True, "selectedCount": 0, "availableCount": 4, "availableSeats": []},
            {"ready": True, "selectedCount": 2, "availableCount": 2, "selectedSeats": ["F5", "F6"]},
        ]
    )

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def fake_inventory():
        return next(inventories)

    async def fake_pick(_inventory, _needed):
        events.append("pick")
        return True

    async def fake_false():
        return False

    async def fake_sleep(_value: float):
        return None

    bot._alerted.add("seat_gap")  # noqa: SLF001 - skip the popup check here
    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_read_seat_inventory", fake_inventory)
    monkeypatch.setattr(bot, "_select_available_seats", fake_pick)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_false)
    monkeypatch.setattr(bot, "_close_dialog_if_present", fake_false)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True  # noqa: SLF001
    assert events == ["pick", "settle", "continue"]
    assert any(line.startswith("⏱ 選座位 → 按繼續") for line in reports)


def test_sweetalert_popup_is_not_counted_as_loading():
    # VieShow keeps an empty "swal2-container swal2-fade" on the page at all
    # times; counting it as busy cost ~3 s per sold-out retry.
    busy_line = next(line for line in flow_module.READ_PAGE_STATE_JS.splitlines() if "hasBusyOverlay:" in line)
    assert "swal2" not in busy_line


@pytest.mark.asyncio
async def test_sold_out_popup_is_answered_before_the_continue_wait(monkeypatch):
    bot = _make_bot()
    url = "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on"
    bot._continue_url, bot._continue_clicks = url, 1  # noqa: SLF001 - continue already pressed here
    states = iter([{"state": "ticket_type", "url": url},
                   {"state": "order_confirm", "url": url.replace("?agree=on", "Home/OrderConfirm")}])
    events: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def popup_ok():
        events.append("popup_ok")
        return True

    async def pending(*_args):
        events.append("pending")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", popup_ok)
    monkeypatch.setattr(bot, "_continue_pending", pending)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True  # noqa: SLF001
    assert events == ["popup_ok"]  # never sat in the pending wait


@pytest.mark.asyncio
async def test_answered_popup_is_not_clicked_again_while_it_fades():
    bot = _make_bot()
    clicks: list[str] = []

    async def evaluate(expr: str):
        if expr == flow_module.READ_NO_SEAT_OK_BUTTON_JS:
            return {"x": 1, "y": 1, "path": "html > body:nth-of-type(1)"}
        clicks.append("click")
        return True

    bot.cdp = type("FakeCDP", (), {"evaluate": staticmethod(evaluate)})()
    bot._report = lambda _msg: None  # type: ignore[method-assign]
    bot._continue_sent_at = asyncio.get_running_loop().time()  # noqa: SLF001
    assert await bot._click_no_seat_ok_if_present() is True  # noqa: SLF001
    assert await bot._click_no_seat_ok_if_present() is False  # noqa: SLF001 - same popup fading out
    assert len(clicks) == 1
    bot._continue_sent_at = asyncio.get_running_loop().time() + 0.001  # noqa: SLF001 - pressed continue again
    assert await bot._click_no_seat_ok_if_present() is True  # noqa: SLF001 - a new popup is answered
    assert len(clicks) == 2


@pytest.mark.asyncio
async def test_sold_out_retry_presses_continue_on_the_configured_beat(monkeypatch):
    from ticket_bot.vieshow_takeover_v3.timing import VieShowTiming

    bot = _make_bot()
    bot.timing = VieShowTiming(soldout_retry=1.5)
    url = "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on"
    loop = asyncio.get_running_loop()
    bot._ticket_qty_ready = True  # noqa: SLF001
    bot._continue_sent_at = loop.time()  # noqa: SLF001 - last press just now
    bot._no_seat_at = loop.time()  # noqa: SLF001 - and VieShow said "no seats"
    states = iter([{"state": "ticket_type", "url": url},
                   {"state": "order_confirm", "url": url.replace("?agree=on", "Home/OrderConfirm")}])
    waits: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):
        return None

    async def fake_read_state():
        return next(states)

    async def no_popup():
        return False

    async def sleep_unless_stopped(seconds: float):
        waits.append(seconds)

    async def press(_since, _what, **_options):
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", no_popup)
    monkeypatch.setattr(bot, "_sleep_unless_stopped", sleep_unless_stopped)
    monkeypatch.setattr(bot, "_continue_after_change", press)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True  # noqa: SLF001
    assert len(waits) == 1 and 1.3 < waits[0] <= 1.5
    assert bot._no_seat_at is None  # noqa: SLF001


def test_blocked_page_wins_over_ticket_url():
    # Akamai keeps the original URL on its deny page; routing by URL alone
    # would keep reloading ticket.aspx into the block.
    bot = _make_bot()
    assert bot._state_from_url(
        "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx",
        "blocked",
    ) == "blocked"


@pytest.mark.asyncio
async def test_blocked_page_stops_without_reloading(monkeypatch):
    bot = _make_bot()

    async def ready(timeout):
        return {
            "state": "blocked",
            "blockedReason": "Akamai Access Denied (403)",
            "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx",
        }

    async def no_send(*args, **kwargs):
        pytest.fail("Must not reload or send CDP commands on a block page")

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot.cdp, "_send", no_send)
    assert await bot._run_state_machine() is False
    assert bot.blocked_reason == "Akamai Access Denied (403)"


def test_state_from_url_detects_vieshow_error_page():
    bot = _make_bot()
    url = "https://www.vscinemas.com.tw/vsTicketing/error.html?aspxerrorpath=/vsTicketing/ticketing/ticket.aspx"
    assert bot._state_from_url(url, "ticket_showtime") == "site_error"


@pytest.mark.asyncio
async def test_site_error_backs_off_then_returns_to_showtime_page(monkeypatch):
    bot = _make_bot()
    sent: list[tuple[str, dict]] = []
    slept: list[float] = []
    showtime = "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=12|QS&movie=HO00018205"
    error = "https://www.vscinemas.com.tw/vsTicketing/error.html?aspxerrorpath=/vsTicketing/ticketing/ticket.aspx"
    pages = iter([
        {"state": "ticket_showtime", "url": showtime + "#"},
        {"state": "unknown", "url": error},
        {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"},
    ])

    async def ready(timeout):
        return next(pages)

    async def send(method, params=None):
        sent.append((method, params or {}))
        return {}

    async def fake_sleep(seconds):
        slept.append(seconds)

    async def no_sale_wait():
        return False  # stay on the showtime page for this step

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_wait_for_sale_window", no_sale_wait)
    monkeypatch.setattr(bot.cdp, "_send", send)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert ("Page.navigate", {"url": showtime}) in sent
    assert sum(s for s in slept if s == 0.5) >= flow_module.SITE_ERROR_BACKOFF_SECONDS[0]
    assert bot._site_error_count == 0  # reset once we left the error page


@pytest.mark.asyncio
async def test_sale_countdown_logs_sparsely_when_far_away(monkeypatch):
    bot = _make_bot()
    sale = datetime(2026, 11, 25, 12, 0, 0)
    bot._sale_time_dt = sale  # noqa: SLF001
    clock = [sale - timedelta(hours=2)]
    reports: list[str] = []

    class FakeDatetime:
        @staticmethod
        def now():
            return clock[0]

    async def fake_send(method, params):
        return {}

    async def fake_sleep(value: float):
        return None

    monkeypatch.setattr(flow_module, "datetime", FakeDatetime)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    bot.set_status_callback(reports.append)

    # An hour of one-second polls far from the sale: one marker per 5 minutes.
    for _ in range(3600):
        await bot._wait_for_sale_window()
        clock[0] += timedelta(seconds=1)
    countdown = [r for r in reports if r.startswith("等待開賣：還有")]
    assert 11 <= len(countdown) <= 13
    assert countdown[0] == "等待開賣：還有 02:00:00"

    # The final ten seconds are logged every second.
    reports.clear()
    clock[0] = sale - timedelta(seconds=10)
    for _ in range(10):
        await bot._wait_for_sale_window()
        clock[0] += timedelta(seconds=1)
    assert len([r for r in reports if r.startswith("等待開賣：還有")]) == 10


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.vscinemas.com.tw/vsTicketingSP3/ticketing/ticket.aspx?cinema=34|TX&movie=HO00018250", "ticket_showtime"),
        ("https://www.vscinemas.com.tw/vsTicketingSP3/ticketing/booking.aspx?cinema=34|TX", "booking_option"),
        ("https://www.vscinemas.com.tw/vsTicketingSP3/error.html?aspxerrorpath=/x", "site_error"),
        ("https://sales.vscinemas.com.tw/VieShowTicketD4/?agree=on&cinemacode=34", "ticket_type"),
        ("https://sales.vscinemas.com.tw/VieShowTicketD4/Home/SelectSeats", "seat_selection"),
        ("https://sales.vscinemas.com.tw/VieShowTicketD4/Home/OrderConfirm", "order_confirm"),
        ("https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=1|TP&movie=HO1", "ticket_showtime"),
        ("https://sales.vscinemas.com.tw/LiveTicketT2/Home/SelectSeats", "seat_selection"),
    ],
)
def test_every_copy_of_the_booking_app_is_routed(url, expected):
    # The SP3 showtime page reads as "seat" by its text (it explains seat
    # rules); the URL must decide.
    assert VieShowTakeoverV3._state_from_url(url, "seat_selection") == expected


def test_unrelated_pages_are_not_mistaken_for_booking_steps():
    assert VieShowTakeoverV3._state_from_url("https://www.vscinemas.com.tw/vsweb/film/index.aspx", "unknown") == "unknown"


@pytest.mark.asyncio
async def test_ticket_page_is_reported_once_with_the_picked_showtime():
    bot = _make_bot()
    seen: list[tuple[str, dict]] = []
    bot.set_ticket_page_callback(lambda url, info: seen.append((url, info)))
    bot._picked_showtime = {"movie": "(數位)黑球", "date": "11/24", "time": "20:50", "cinema": "信義"}  # noqa: SLF001
    url = "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on&cinemacode=1&txtSessionId=1889380"

    await bot._remember_ticket_page(url + "#top")  # noqa: SLF001
    await bot._remember_ticket_page(url)  # noqa: SLF001
    assert seen == [(url, {"movie": "(數位)黑球", "date": "11/24", "time": "20:50", "cinema": "信義"})]


@pytest.mark.asyncio
async def test_failed_case_save_never_stops_the_run():
    bot = _make_bot()
    reports: list[str] = []
    bot._report = reports.append  # type: ignore[method-assign]
    bot._picked_showtime = {"movie": "x"}  # noqa: SLF001

    def broken(_url, _info):
        raise OSError("disk full")

    bot.set_ticket_page_callback(broken)
    await bot._remember_ticket_page("https://sales.vscinemas.com.tw/VieShowTicketT2/?txtSessionId=1")  # noqa: SLF001
    assert any("沒有存成案件" in line for line in reports)


@pytest.mark.asyncio
async def test_pages_without_a_session_id_are_not_reported():
    bot = _make_bot()
    seen: list[str] = []
    bot.set_ticket_page_callback(lambda url, info: seen.append(url))
    await bot._remember_ticket_page("https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats")  # noqa: SLF001
    assert seen == []


def test_order_hand_off_hop_is_never_acted_on():
    # Its text reads like the ticket page; acting on it pressed look-alike
    # "continue" buttons while the real page was still loading.
    for js_state in ("ticket_type", "seat_selection", "unknown"):
        assert VieShowTakeoverV3._state_from_url("https://www.vscinemas.com.tw/order/", js_state) == "unknown"


def _full_ticket_selects(selected_index: int):
    return [{
        "domIndex": 1, "rowText": "全票", "label": "一般票種 全票", "visible": False,
        "selectedIndex": selected_index,
        "options": [{"index": i, "text": str(i), "value": str(i)} for i in range(5)],
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize("ready, expect_set", [(False, True), (True, False)])
async def test_restored_ticket_count_is_reapplied_until_ready(monkeypatch, ready, expect_set):
    # history.back() after an error page restores the select to 1 without the
    # page's change handler: total stays 0 and "continue" stays disabled.
    bot = _make_bot()
    bot.event.ticket_count = 1
    bot._ticket_qty_ready = ready
    calls = []

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_TICKET_SELECTS_JS:
            return _full_ticket_selects(selected_index=1)
        return {}

    async def fake_set_select_index(dom_index, target_index):
        calls.append((dom_index, target_index))
        return True

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_set_select_index", fake_set_select_index)

    assert await bot._select_general_full_ticket_count() is True
    assert calls == ([(1, 1)] if expect_set else [])
    assert bot._ticket_qty_ready is True


@pytest.mark.asyncio
async def test_disabled_continue_is_never_swapped_for_another_button(monkeypatch):
    bot = _make_bot()
    seen = []

    async def fake_evaluate(expr: str):
        seen.append(expr)
        if expr == flow_module.READ_PRIMARY_CONTINUE_BUTTON_JS:
            return {"disabled": True, "label": "繼續"}
        return True

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._click_primary_continue() is False
    assert bot._continue_disabled is True
    assert flow_module.CLICK_PRIMARY_CONTINUE_JS not in seen
