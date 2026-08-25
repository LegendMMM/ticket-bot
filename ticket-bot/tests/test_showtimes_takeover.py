from __future__ import annotations

import pytest

from ticket_bot.config import AppConfig, EventConfig, SessionConfig
import ticket_bot.showtimes_takeover.flow as flow_module
from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow, read_showtime_options


def _make_bot() -> ShowtimesTakeoverFlow:
    cfg = AppConfig()
    cfg.showtimes.takeover.enabled = True
    cfg.showtimes.takeover.cdp_url = "http://127.0.0.1:9222"
    cfg.showtimes.takeover.page_url_substring = "showtimes.com.tw/ticketing"
    cfg.showtimes.ticket_type = "full"
    cfg.showtimes.manual_seat_selection = True
    cfg.showtimes.skip_concessions = True
    event = EventConfig(
        name="ShowTimes",
        platform="showtimes",
        url="https://www.showtimes.com.tw/ticketing",
        ticket_count=2,
    )
    return ShowtimesTakeoverFlow(cfg, event, session=SessionConfig())


@pytest.mark.asyncio
async def test_read_showtime_options_connects_and_returns(monkeypatch):
    calls: list[str] = []

    class FakeCDP:
        async def connect(self, cdp_url: str, page_url_substring: str):
            calls.append(f"connect:{cdp_url}:{page_url_substring}")
            return None

        async def evaluate(self, _expr: str):
            calls.append("evaluate")
            return [{"optionId": "0", "text": "19:00"}]

        async def close(self):
            calls.append("close")
            return None

    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.CDPTakeoverEngine", FakeCDP)
    result = await read_showtime_options(
        cdp_url="http://127.0.0.1:9222",
        page_url_substring="showtimes.com.tw/ticketing",
    )

    assert result == [{"optionId": "0", "text": "19:00"}]
    assert calls == [
        "connect:http://127.0.0.1:9222:showtimes.com.tw/ticketing",
        "evaluate",
        "close",
    ]


def test_state_from_url_mapping():
    bot = _make_bot()
    assert bot._state_from_url("https://www.showtimes.com.tw/ticketing/selectEvents/0/1?date=2026-04-12", "unknown") == "select_events"
    assert bot._state_from_url("https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123", "unknown") == "select_ticket_types"
    assert bot._state_from_url("https://www.showtimes.com.tw/ticketing/cart/selectSeats", "unknown") == "select_seats"
    assert bot._state_from_url("https://www.showtimes.com.tw/ticketing/cart/selectConcessions", "unknown") == "select_concessions"
    assert bot._state_from_url("https://www.showtimes.com.tw/ticketing/cart/confirmOrder", "unknown") == "confirm_order"


def test_flow_auto_accepts_browser_dialogs():
    bot = _make_bot()
    assert bot.cdp._auto_accept_dialogs is True  # noqa: SLF001


def test_pick_showtime_option_prefers_keyword():
    options = [
        {"optionId": "0", "text": "15:10"},
        {"optionId": "1", "text": "19:00"},
    ]
    chosen = ShowtimesTakeoverFlow._pick_showtime_option(options, preferred_text="19:00")
    assert chosen is not None
    assert chosen["optionId"] == "1"


def test_pick_ticket_row_prefers_full_ticket():
    rows = [
        {"label": "學生票", "quantity": 0, "top": 200},
        {"label": "全票", "quantity": 0, "top": 100},
    ]
    chosen = ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full")
    assert chosen is not None
    assert "全票" in chosen["label"]


@pytest.mark.asyncio
async def test_wait_manual_seat_selection_clicks_next(monkeypatch):
    bot = _make_bot()
    events: list[str] = []

    states = iter(
        [
            {"state": "select_seats", "url": "https://www.showtimes.com.tw/ticketing/cart/selectSeats"},
            {"state": "select_concessions", "url": "https://www.showtimes.com.tw/ticketing/cart/selectConcessions"},
        ]
    )

    async def fake_read_state():
        return next(states)

    async def fake_click_next(step_name: str):
        events.append(f"next:{step_name}")
        return True

    async def fake_popup():
        return False

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_SEAT_STATUS_JS:
            return {"selectedCount": 2, "requiredFromPage": 2}
        return None

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_next_button", fake_click_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot._wait_manual_seat_selection()

    assert result is True
    assert events == ["next:seat selection"]


@pytest.mark.asyncio
async def test_run_state_machine_happy_path(monkeypatch):
    bot = _make_bot()
    events: list[str] = []
    states = iter(
        [
            {"state": "select_events", "url": "https://www.showtimes.com.tw/ticketing/selectEvents/0/1"},
            {"state": "select_ticket_types", "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123"},
            {"state": "select_seats", "url": "https://www.showtimes.com.tw/ticketing/cart/selectSeats"},
            {"state": "select_concessions", "url": "https://www.showtimes.com.tw/ticketing/cart/selectConcessions"},
            {"state": "confirm_order", "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"},
        ]
    )

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_wait_sale():
        events.append("sale_ready")
        return True

    async def fake_click_showtime():
        events.append("showtime")
        return True

    async def fake_set_ticket_qty():
        events.append("ticket_qty")
        return True

    async def fake_click_next(step_name: str):
        events.append(f"next:{step_name}")
        return True

    async def fake_wait_manual_seat():
        events.append("manual_seat_wait")
        return True

    async def fake_popup():
        return False

    async def fake_no_seat_popup():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_wait_sale)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr(bot, "_set_ticket_quantity", fake_set_ticket_qty)
    monkeypatch.setattr(bot, "_click_next_button", fake_click_next)
    monkeypatch.setattr(bot, "_wait_manual_seat_selection", fake_wait_manual_seat)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_no_seat_popup)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert "showtime" in events
    assert "ticket_qty" in events
    assert "manual_seat_wait" in events
    assert "next:concessions" in events


@pytest.mark.asyncio
async def test_confirm_order_stops_before_clicking_any_popup(monkeypatch):
    bot = _make_bot()

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {
            "state": "confirm_order",
            "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
        }

    async def fail_if_clicked():
        raise AssertionError("confirmOrder must stop before any confirmation click")

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_popup_confirm", fail_if_clicked)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fail_if_clicked)

    assert await bot._run_state_machine() is True
    assert bot.last_success_info == "Reached ShowTimes confirm order page"


@pytest.mark.asyncio
async def test_click_no_seat_ok_if_present(monkeypatch):
    bot = _make_bot()
    events: list[str] = []

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_NO_SEAT_OK_BUTTON_JS:
            return {"x": 500, "y": 520, "label": "確定"}
        return None

    async def fake_move_and_click(x: float, y: float):
        events.append(f"click:{x}:{y}")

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
async def test_no_seat_popup_retries_same_showtime_after_one_second(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {"state": "select_events", "url": "https://www.showtimes.com.tw/ticketing/selectEvents/0/1"},
            {"state": "confirm_order", "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"},
        ]
    )
    no_seat_results = iter([True, False])
    sleeps: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_no_seat_popup():
        return next(no_seat_results)

    async def fake_popup():
        return False

    async def fake_sleep(value: float):
        sleeps.append(value)

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", fake_no_seat_popup)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert flow_module.SHOWTIME_RETRY_DELAY_SECONDS in sleeps


@pytest.mark.asyncio
async def test_run_reloads_and_retries_after_cdp_timeout(monkeypatch):
    bot = _make_bot()
    events: list[str] = []
    attempts = 0

    class Target:
        url = "https://www.showtimes.com.tw/ticketing/selectEvents/0/1"
        title = "ShowTimes"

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
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot.run()

    assert result is True
    assert attempts == 2
    assert any(event.startswith("send:Page.reload:") for event in events)


@pytest.mark.asyncio
async def test_run_reconnects_when_reload_fails(monkeypatch):
    bot = _make_bot()
    events: list[str] = []
    attempts = 0
    connect_count = 0

    class Target:
        url = "https://www.showtimes.com.tw/ticketing/selectEvents/0/1"
        title = "ShowTimes"

    async def fake_connect(*, cdp_url: str, page_url_substring: str):
        nonlocal connect_count
        connect_count += 1
        events.append(f"connect:{cdp_url}:{page_url_substring}")
        return Target()

    async def fake_close():
        events.append("close")

    async def fake_send(method: str, params: dict | None = None):
        events.append(f"send:{method}:{params}")
        if method == "Page.reload":
            raise CDPError("WebSocket closed")
        return {}

    async def fake_run_state_machine():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise EOFError("WebSocket closed")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot.cdp, "connect", fake_connect)
    monkeypatch.setattr(bot.cdp, "close", fake_close)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr(bot, "_run_state_machine", fake_run_state_machine)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot.run()

    assert result is True
    assert connect_count == 2
    assert "close" in events


@pytest.mark.asyncio
async def test_run_stops_after_bounded_cdp_recovery_attempts(monkeypatch):
    bot = _make_bot()
    attempts = 0

    class Target:
        url = "https://www.showtimes.com.tw/ticketing/selectEvents/0/1"
        title = "ShowTimes"

    async def fake_connect(*, cdp_url: str, page_url_substring: str):  # noqa: ARG001
        return Target()

    async def fake_send(method: str, params: dict | None = None):  # noqa: ARG001
        return {}

    async def fake_run_state_machine():
        nonlocal attempts
        attempts += 1
        raise CDPError("CDP command timed out: Runtime.evaluate")

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot.cdp, "connect", fake_connect)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr(bot, "_run_state_machine", fake_run_state_machine)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot.run()

    assert result is False
    assert attempts == flow_module.CDP_MAX_RECOVERY_ATTEMPTS + 1
