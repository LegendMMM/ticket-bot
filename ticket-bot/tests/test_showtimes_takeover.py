from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ticket_bot.config import AppConfig, EventConfig, SessionConfig
import ticket_bot.showtimes_takeover.flow as flow_module
from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow, read_showtime_options
import ticket_bot.vieshow_takeover_v3.flow as vieshow_flow_module


def _make_bot(*, observe_confirmation: bool = False) -> ShowtimesTakeoverFlow:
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
    bot = ShowtimesTakeoverFlow(cfg, event, session=SessionConfig())
    if not observe_confirmation:
        # Unrelated flow tests mock navigation; observation has dedicated URL-only tests.
        async def stable_confirmation():
            return True

        bot._wait_for_stable_confirm_order = stable_confirmation

    # Flow tests mock each step; the site itself is idle unless a test says otherwise.
    async def idle_site():
        return {"busy": False}

    bot._read_site_status = idle_site
    return bot


@pytest.mark.asyncio
@pytest.mark.parametrize("minute", range(60))
async def test_ticket_retries_normally_every_minute_even_with_legacy_schedule(monkeypatch, minute):
    bot = _make_bot()
    # Legacy config must not re-enable the removed 12-minute / low-frequency gate.
    bot.timing.ticket_release_schedule = True
    bot._last_state = "select_ticket_types"
    now = datetime(2026, 9, 15, 14, minute, 30, tzinfo=flow_module.TAIPEI_TIMEZONE)
    monkeypatch.setattr(flow_module, "datetime", SimpleNamespace(now=lambda _tz: now))
    ticket_state = {
        "state": "select_ticket_types",
        "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
    }
    states = iter([ticket_state, ticket_state, ticket_state, {
        "state": "confirm_order",
        "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
    }])
    no_seat_results = iter(["", "retry-ticket", ""])
    next_calls = []
    sleeps = []

    async def fake_ready(timeout=1.0):
        return None

    async def fake_state():
        return next(states)

    async def fake_no_seat():
        return next(no_seat_results)

    async def fake_quantity():
        return True

    async def fake_next(step):
        next_calls.append(step)
        return True

    async def fake_popup():
        return False

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bot, "_wait_page_ready", fake_ready)
    monkeypatch.setattr(bot, "_read_state", fake_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat)
    monkeypatch.setattr(bot, "_set_ticket_quantity", fake_quantity)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert next_calls == ["ticket type", "ticket type"]
    assert sleeps == [bot.timing.ticket_status_scan_seconds] * 3


def test_ticket_retry_keeps_inflight_timeout_but_has_no_release_schedule():
    import inspect
    source = inspect.getsource(ShowtimesTakeoverFlow._run_state_machine)
    assert "_ticket_retry_allowed" not in source
    assert "ticket_next_retry_seconds" in source
    assert "if not self._ticket_next_inflight:" in source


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


def test_flow_does_not_auto_accept_browser_dialogs():
    bot = _make_bot()
    assert bot.cdp._auto_accept_dialogs is False  # noqa: SLF001


def test_no_seat_refresh_interval_matches_vieshow():
    assert (
        flow_module.SEAT_STALE_REFRESH_SECONDS
        == vieshow_flow_module.SHOWTIME_RETRY_DELAY_SECONDS
        == 1.0
    )


def test_sale_time_is_normalized_to_taipei_timezone():
    naive = flow_module._parse_sale_time("2026-08-26 12:00:00")
    offset = flow_module._parse_sale_time("2026-08-26T04:00:00+00:00")

    assert naive is not None
    assert offset is not None
    assert naive.utcoffset() == timedelta(hours=8)
    assert offset.utcoffset() == timedelta(hours=8)
    assert offset.hour == 12


@pytest.mark.asyncio
async def test_sale_window_asks_once_then_holds_the_click_until_the_opening_second(monkeypatch):
    bot = _make_bot()
    clock = [datetime(2026, 12, 28, 14, 59, 50, 300000, tzinfo=flow_module.TAIPEI_TIMEZONE)]
    opening = datetime(2026, 12, 28, 15, 0, tzinfo=flow_module.TAIPEI_TIMEZONE)
    monkeypatch.setattr(flow_module, "datetime", SimpleNamespace(now=lambda _tz: clock[0]))

    async def fake_sleep(value: float):
        clock[0] += timedelta(seconds=value)

    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    # First click: nobody knows the opening time yet, so the site is asked right away.
    assert await bot._wait_for_sale_window() is True
    assert clock[0].second == 50

    bot._sale_time_probed = True
    bot._official_sale_time = opening
    rounds = 0
    while not await bot._wait_for_sale_window():
        rounds += 1
        assert clock[0] < opening, "no click may be allowed before the sale opens"
    assert rounds >= 5
    assert opening <= clock[0] <= opening + timedelta(milliseconds=20)
    assert await bot._wait_for_sale_window() is True, "after the opening every round may click"


@pytest.mark.asyncio
async def test_sale_window_uses_the_configured_time_only_when_the_site_gives_none(monkeypatch):
    bot = _make_bot()
    sleeps: list[float] = []

    async def fake_sleep(value: float):
        sleeps.append(value)

    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)
    later = datetime.now(flow_module.TAIPEI_TIMEZONE) + timedelta(minutes=5)
    bot._sale_time = later

    assert await bot._wait_for_sale_window() is True, "a configured time must not skip the first question"
    bot._sale_time_probed = True
    assert await bot._wait_for_sale_window() is False
    # The site says it is open already: its word wins over a wrong configured time.
    bot._official_sale_time = later - timedelta(minutes=10)
    assert await bot._wait_for_sale_window() is True

    unknown = _make_bot()
    unknown._sale_time_probed = unknown._sale_refused_without_time = True
    sleeps.clear()
    assert await unknown._wait_for_sale_window() is True
    assert sleeps == [flow_module.PRESALE_UNKNOWN_RETRY_SECONDS]


@pytest.mark.asyncio
async def test_failed_first_click_does_not_count_as_asking_the_site(monkeypatch):
    bot = _make_bot()

    async def nothing_there(_expr):
        return []

    monkeypatch.setattr(bot.cdp, "evaluate", nothing_there)
    assert await bot._click_showtime() is False
    assert bot._sale_time_probed is False


def test_pick_showtime_option_prefers_keyword():
    options = [
        {"optionId": "0", "text": "15:10"},
        {"optionId": "1", "text": "19:00"},
    ]
    chosen = ShowtimesTakeoverFlow._pick_showtime_option(options, preferred_text="19:00")
    assert chosen is not None
    assert chosen["optionId"] == "1"


def test_pick_showtime_option_never_falls_back_when_target_is_missing():
    options = [
        {"optionId": "0", "text": "15:10"},
        {"optionId": "1", "text": "19:00"},
    ]

    assert (
        ShowtimesTakeoverFlow._pick_showtime_option(
            options,
            preferred_text="21:30",
        )
        is None
    )


def test_pick_showtime_option_uses_text_when_saved_index_moved():
    options = [
        {"optionId": "0", "text": "15:10"},
        {"optionId": "1", "text": "19:00"},
    ]

    chosen = ShowtimesTakeoverFlow._pick_showtime_option(
        options,
        preferred_option_id="0",
        preferred_text="19:00",
    )

    assert chosen is not None
    assert chosen["optionId"] == "1"


@pytest.mark.asyncio
async def test_click_showtime_uses_guarded_dom_click_without_mouse_events(monkeypatch):
    bot = _make_bot()
    bot.config.showtimes.showtime_keyword = "19:00"
    target = {"optionId": "1", "text": "19:00", "x": 500, "y": 300}
    calls: list[str] = []

    async def fake_evaluate(expr: str):
        calls.append(expr)
        if expr == flow_module.READ_SHOWTIME_BUTTONS_JS:
            return [
                {"optionId": "0", "text": "15:10", "x": 400, "y": 300},
                target,
            ]
        if expr == flow_module._click_showtime_js(target):
            return {"clicked": True, "optionId": "1", "text": "19:00"}
        return None

    async def fail_mouse_event(*_args, **_kwargs):
        raise AssertionError("showtime click must not use CDP mouse events")

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot.cdp, "dispatch_click", fail_mouse_event)

    assert await bot._click_showtime() is True
    assert calls[-1] == flow_module._click_showtime_js(target)


@pytest.mark.parametrize(
    "script",
    [flow_module.READ_SHOWTIME_BUTTONS_JS, flow_module.CLICK_SHOWTIME_JS_TEMPLATE],
)
def test_showtime_click_prefers_real_handler_before_cursor_card(script: str):
    assert "const clickTargetOf" in script
    assert 'typeof current.onclick === "function"' in script
    assert "handlerTarget" in script
    assert "fallbackTarget" in script
    assert script.index("handlerTarget") < script.index("fallbackTarget")


def test_presale_popup_handler_matches_the_real_showtimes_copy_and_close_button():
    script = flow_module.READ_PRESALE_CLOSE_BUTTON_JS

    assert r"\u5c1a\u672a\u958b\u653e\u552e\u7968" in script  # 尚未開放售票
    assert r"\u5f8c\u518d\u5617\u8a66\u8a02\u7968" in script  # 後再嘗試訂票
    assert r"\u95dc\u9589" in script  # 關閉
    assert "confirmOrder" in script


def test_ui_refreshes_stale_showtime_and_uses_taipei_datetime_input():
    template = (
        Path(__file__).resolve().parents[1]
        / "showtimes_bot"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")

    assert 'id="sale_time" type="datetime-local"' in template
    assert "await loadShowtimes(true)" in template
    assert "const previousOptionId" in template
    assert 'String(option.value || "") === previousOptionId' in template


@pytest.mark.asyncio
async def test_presale_popup_updates_retry_clock_from_official_message(monkeypatch):
    bot = _make_bot()

    async def fake_evaluate(expr: str):
        assert expr == flow_module.READ_PRESALE_CLOSE_BUTTON_JS
        return {
            "clicked": True,
            "label": "關閉",
            "message": "尚未開放售票，請在 2026/08/26 12:00 後再嘗試訂票",
            "saleTime": "2026/08/26 12:00",
        }

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    before = datetime(2026, 8, 26, 11, 0, tzinfo=flow_module.TAIPEI_TIMEZONE)
    after = before + timedelta(hours=1, seconds=1)
    monkeypatch.setattr(flow_module, "datetime", SimpleNamespace(
        now=lambda _tz: before, fromisoformat=datetime.fromisoformat, strptime=datetime.strptime))
    assert await bot._dismiss_presale_if_present() is True
    assert bot._official_sale_time is not None
    assert bot._official_sale_time.strftime("%Y-%m-%d %H:%M %z") == "2026-08-26 12:00 +0800"

    # Refused just after the opening: the popup is closed and the click goes out in the same round.
    monkeypatch.setattr(flow_module, "datetime", SimpleNamespace(
        now=lambda _tz: after, fromisoformat=datetime.fromisoformat, strptime=datetime.strptime))
    assert await bot._dismiss_presale_if_present() is False


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "https://example.com/ticketing/selectEvents/91/12956",
        "http://www.showtimes.com.tw/ticketing/selectEvents/91/12956",
        "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
        "https://www.showtimes.com.tw/ticketing",
    ],
)
def test_saved_event_restore_rejects_unsafe_urls(unsafe_url: str):
    assert flow_module._validated_select_events_url(unsafe_url) == ""


@pytest.mark.asyncio
async def test_saved_event_restore_accepts_same_event_after_url_normalization(monkeypatch):
    bot = _make_bot()
    bot._target_event_url = (
        "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    )
    bot._event_restore_pending = True

    async def fail_navigate():
        raise AssertionError("same selectEvents identity must not be redirected again")

    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fail_navigate)

    current_url = (
        "https://showtimes.com.tw/ticketing/selectEvents/91/12956/"
        "?date=2026-08-29&source=restore"
    )
    assert await bot._resume_saved_event_page("select_events", current_url) is False
    assert bot._event_restore_pending is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "url"),
    [
        (
            "select_ticket_types",
            "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759010",
        ),
        ("select_seats", "https://www.showtimes.com.tw/ticketing/cart/selectSeats"),
        (
            "select_concessions",
            "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
        ),
        ("confirm_order", "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"),
    ],
)
async def test_saved_event_navigation_never_rewinds_an_active_checkout(
    monkeypatch, state: str, url: str
):
    bot = _make_bot()
    bot._target_event_url = (
        "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    )

    async def fake_read_state():
        return {"state": state, "url": url}

    async def fail_evaluate(_expr: str):
        raise AssertionError("an active checkout must never be redirected to selectEvents")

    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", fail_evaluate)

    assert await bot._navigate_to_saved_event_page() is False


@pytest.mark.asyncio
async def test_saved_event_restore_cancels_when_checkout_already_advanced(monkeypatch):
    bot = _make_bot()
    bot._target_event_url = (
        "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    )
    bot._event_restore_pending = True
    bot._event_restore_inflight = True
    bot._event_restore_started_at = 123.0

    async def fail_navigate():
        raise AssertionError("an active checkout must cancel restoration before navigation")

    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fail_navigate)

    current_url = "https://www.showtimes.com.tw/ticketing/cart/selectSeats"
    assert await bot._resume_saved_event_page("select_seats", current_url) is False
    assert bot._event_restore_pending is False
    assert bot._event_restore_inflight is False
    assert bot._event_restore_started_at == 0.0


@pytest.mark.asyncio
async def test_presale_popup_is_closed_before_retrying_the_same_showtime(monkeypatch):
    bot = _make_bot()
    event_url = "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    states = iter(
        [
            {"state": "select_events", "url": event_url},
            {"state": "select_events", "url": event_url},
            {"state": "confirm_order", "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"},
        ]
    )
    presale_results = iter([True, False])
    clicks: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_presale():
        return next(presale_results)

    async def fake_false():
        return False

    async def fake_wait_sale():
        return True

    async def fake_click_showtime():
        clicks.append("showtime")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fake_presale, raising=False)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_false)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_false)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_wait_sale)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert clicks == ["showtime"]


def test_special_ticket_selector_supports_icon_only_controls():
    assert "lucide-plus" in flow_module.READ_TICKET_ROWS_JS
    assert "lucide-minus" in flow_module.READ_TICKET_ROWS_JS
    assert "[data-slot='card']" in flow_module.READ_TICKET_ROWS_JS


def test_pick_ticket_row_prefers_full_ticket():
    rows = [
        {"label": "學生票", "quantity": 0, "top": 200},
        {"label": "全票", "quantity": 0, "top": 100},
    ]
    chosen = ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full")
    assert chosen is not None
    assert "全票" in chosen["label"]


@pytest.mark.asyncio
async def test_set_special_ticket_quantity_uses_atomic_dom_clicks(monkeypatch):
    bot = _make_bot()
    bot.config.showtimes.ticket_type = "脫口秀特別場套票"  # explicit opt-in to a named bundle
    rows = iter(
        [
            [{"rowId": "0", "label": "脫口秀特別場套票", "quantity": 0, "top": 100}],
            [{"rowId": "0", "label": "脫口秀特別場套票", "quantity": 2, "top": 100}],
        ]
    )
    calls: list[str] = []

    async def fake_evaluate(expr: str):
        calls.append(expr)
        if expr == flow_module.READ_TICKET_ROWS_JS:
            return next(rows)
        if expr == flow_module._set_ticket_quantity_js(0, 2, "脫口秀特別場套票"):
            return {"changed": True, "reason": "ready", "quantity": 2, "target": 2}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is True
    assert flow_module._set_ticket_quantity_js(0, 2, "脫口秀特別場套票") in calls
    assert "requestAnimationFrame" not in flow_module.SET_TICKET_QUANTITY_JS_TEMPLATE
    assert "MutationObserver" in flow_module.SET_TICKET_QUANTITY_JS_TEMPLATE


@pytest.mark.asyncio
async def test_set_ticket_quantity_rejects_zero_after_click_claims_success(monkeypatch):
    bot = _make_bot()
    bot.config.showtimes.ticket_type = "特別場套票"
    rows = iter(
        [
            [{"rowId": "0", "label": "特別場套票", "quantity": 0, "top": 100}],
            [{"rowId": "0", "label": "特別場套票", "quantity": 0, "top": 100}],
        ]
    )

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_TICKET_ROWS_JS:
            return next(rows)
        if expr == flow_module._set_ticket_quantity_js(0, 2, "特別場套票"):
            return {"changed": True, "reason": "ready", "quantity": 2, "target": 2}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is False


def _seat(
    row: int,
    number: int,
    left: float,
    *,
    top: float = 100,
    width: float = 32,
    selected: bool = False,
    available: bool = True,
) -> dict:
    label = f"座位 {row}排{number}號"
    return {
        "key": label,
        "label": label,
        "row": row,
        "number": number,
        "left": left,
        "top": top,
        "width": width,
        "height": 32,
        "selected": selected,
        "available": available,
    }


def test_auto_seat_plan_uses_adjacent_seats_without_crossing_aisle():
    seats = [
        _seat(10, 1, 0),
        _seat(10, 2, 36),
        _seat(10, 3, 108),
        _seat(10, 4, 144),
    ]

    chosen = flow_module._pick_auto_seat_plan(seats, target_count=2)

    assert chosen in [
        ["座位 10排1號", "座位 10排2號"],
        ["座位 10排3號", "座位 10排4號"],
    ]


def test_seat_availability_counts_snapshot_and_deduplicates_own_selection():
    bot = _make_bot()
    messages = []
    bot.set_availability_callback(messages.append)
    seats = [_seat(4, 1, 0), _seat(4, 2, 36), _seat(4, 3, 72, available=False)]
    snapshot = {"routeOk": True, "mapReady": True, "seats": seats}
    bot._record_seat_availability(snapshot)
    bot._record_seat_availability(snapshot)
    seats[0].update(selected=True, available=False)
    bot._record_seat_availability(snapshot)
    assert len(messages) == 1
    assert bot.seat_availability_events[0]["available_count"] == 2
    seats[2]["available"] = True
    bot._record_seat_availability(snapshot)
    assert len(messages) == 2
    assert bot.seat_availability_events[1]["available_count"] == 2
    bot._record_seat_availability({"routeOk": True, "mapReady": False, "seats": []})
    bot._record_seat_availability(snapshot)
    assert len(messages) == 2
    bot._record_seat_availability({"routeOk": True, "mapReady": True, "seats": []})
    bot._record_seat_availability(snapshot)
    assert len(messages) == 3


def test_auto_seat_plan_prefers_center_over_avoiding_one_empty_seat():
    seats = [
        _seat(10, 1, 0),
        _seat(10, 2, 36),
        _seat(10, 3, 72),
        _seat(10, 4, 144),
        _seat(10, 5, 180),
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == [
        "座位 10排2號",
        "座位 10排3號",
    ]


def test_auto_seat_plan_completes_an_existing_selection():
    seats = [
        _seat(10, 1, 0),
        _seat(10, 2, 36, selected=True, available=False),
        _seat(10, 3, 72),
    ]

    chosen = flow_module._pick_auto_seat_plan(seats, target_count=2)

    assert len(chosen) == 1
    assert chosen[0] in {"座位 10排1號", "座位 10排3號"}


def test_auto_seat_plan_returns_empty_when_not_enough_seats():
    seats = [
        _seat(10, 1, 0),
        _seat(10, 2, 36, available=False),
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == []


def test_auto_seat_plan_can_try_one_wide_pair_control_for_two_tickets():
    seats = [_seat(10, 1, 0, width=68)]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == ["座位 10排1號"]


def test_auto_seat_plan_prefers_row_four_center_for_one_ticket():
    seats = [
        _seat(row, number, (number - 1) * 36, top=row * 40)
        for row in (3, 4, 5)
        for number in range(1, 6)
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=1) == ["座位 4排3號"]


def test_auto_seat_plan_prefers_nearby_row_center_over_sideways_on_equal_distance():
    seats = [
        _seat(row, number, (number - 1) * 36, top=row * 40)
        for row in (3, 4, 5)
        for number in range(1, 6)
    ]
    seats = [
        {**seat, "available": False}
        if seat["key"] == "座位 4排3號"
        else seat
        for seat in seats
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=1) == ["座位 5排3號"]


def test_auto_seat_plan_prefers_nearby_center_over_row_four_edge():
    seats = [
        _seat(
            row, number, (number - 1) * 36, top=row * 40,
            available=row != 4 or number == 1,
        )
        for row in (4, 5)
        for number in range(1, 10)
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=1) == ["座位 5排5號"]


def test_auto_seat_plan_does_not_choose_edge_to_avoid_orphan():
    seats = [_seat(4, number, (number - 1) * 36) for number in range(1, 5)]

    assert flow_module._pick_auto_seat_plan(seats, target_count=1) == ["座位 4排2號"]


def test_auto_seat_plan_prefers_nearby_central_pair_over_row_four_edge_pair():
    seats = [
        _seat(
            row, number, (number - 1) * 36, top=row * 40,
            available=row != 4 or number <= 2,
        )
        for row in (4, 5)
        for number in range(1, 11)
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == [
        "座位 5排5號", "座位 5排6號",
    ]


def test_auto_seat_plan_scattered_fallback_stays_near_center():
    seats = [
        _seat(
            row, number, (number - 1) * 36, top=row * 40,
            available=(row, number) in {(4, 1), (4, 9), (5, 5), (6, 5)},
        )
        for row in (4, 5, 6)
        for number in range(1, 10)
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == [
        "座位 5排5號", "座位 6排5號",
    ]


def test_auto_seat_plan_keeps_adjacent_priority_over_central_scattered_seats():
    seats = [
        _seat(
            row, number, (number - 1) * 36, top=row * 40,
            available=(row, number) in {(4, 5), (5, 5), (6, 5), (6, 6)},
        )
        for row in (4, 5, 6)
        for number in range(1, 10)
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == [
        "座位 6排5號", "座位 6排6號",
    ]


def test_auto_seat_plan_skips_other_jobs_seats_without_moving_to_row_four_edge():
    seats = [
        _seat(
            row, number, (number - 1) * 36, top=row * 40,
            available=row != 4 or number == 1,
        )
        for row in (4, 5)
        for number in range(1, 10)
    ]

    assert flow_module._pick_auto_seat_plan(
        seats, target_count=1, blocked_keys={"座位 5排5號"},
    ) == ["座位 5排4號"]


def test_auto_seat_plan_prefers_centered_pair_in_row_four():
    seats = [
        _seat(row, number, (number - 1) * 36, top=row * 40)
        for row in (3, 4, 5)
        for number in range(1, 7)
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=2) == [
        "座位 4排3號",
        "座位 4排4號",
    ]


def test_auto_seat_plan_measures_center_from_sold_seats_too():
    seats = [
        _seat(4, 1, 0),
        _seat(4, 2, 36),
        _seat(4, 3, 72, available=False),
        _seat(4, 4, 108, available=False),
        _seat(4, 5, 144, available=False),
    ]

    assert flow_module._pick_auto_seat_plan(seats, target_count=1) == ["座位 4排2號"]


def test_anchor_seat_plan_starts_at_the_exact_requested_seat():
    seats = [
        _seat(row, number, (number - 1) * 36, top=row * 40)
        for row in (3, 4, 5)
        for number in range(1, 6)
    ]

    assert flow_module._pick_anchor_seat_plan(
        seats,
        target_count=1,
        seat_anchor="4-3",
    ) == ["座位 4排3號"]


def test_anchor_seat_plan_spirals_out_from_an_unavailable_anchor():
    seats = [
        _seat(row, number, (number - 1) * 36, top=row * 40)
        for row in (3, 4, 5)
        for number in range(1, 6)
    ]
    seats = [
        {**seat, "available": False}
        if seat["key"] == "座位 4排3號"
        else seat
        for seat in seats
    ]

    assert flow_module._pick_anchor_seat_plan(
        seats,
        target_count=1,
        seat_anchor="4排3號",
    ) == ["座位 4排4號"]


def test_anchor_seat_plan_prefers_nearest_contiguous_group():
    seats = [_seat(4, number, (number - 1) * 36, top=160) for number in range(1, 7)]

    assert flow_module._pick_anchor_seat_plan(
        seats,
        target_count=2,
        seat_anchor="4排3號",
    ) == ["座位 4排3號", "座位 4排4號"]


def test_anchor_seat_plan_falls_back_to_scattered_seats_in_spiral_order():
    seats = [
        _seat(4, 2, 36, top=160),
        _seat(4, 3, 72, top=160, available=False),
        _seat(4, 4, 144, top=160),
        _seat(5, 3, 72, top=200),
    ]

    assert flow_module._pick_anchor_seat_plan(
        seats,
        target_count=2,
        seat_anchor="4排3號",
    ) == ["座位 5排3號", "座位 4排2號"]


def test_top_right_seat_plan_ignores_adjacency_and_uses_visual_position():
    seats = [
        _seat(1, 1, 0, top=40),
        _seat(1, 9, 300, top=40),
        _seat(1, 5, 150, top=40, available=False),
        _seat(2, 12, 360, top=80),
    ]

    assert flow_module._pick_top_right_seat_plan(seats, target_count=2) == [
        "座位 1排9號",
        "座位 1排1號",
    ]


@pytest.mark.asyncio
async def test_anchor_mode_warns_once_and_falls_back_to_auto_center(monkeypatch):
    bot = _make_bot()
    bot.config.showtimes.manual_seat_selection = False
    bot.config.showtimes.seat_selection_mode = "center_anchor"
    bot.config.showtimes.seat_anchor = "9排9號"
    bot.event.ticket_count = 1
    seats = [_seat(4, number, (number - 1) * 36, top=160) for number in range(1, 6)]
    warnings: list[str] = []
    clicks: list[str] = []
    bot.set_warning_callback(warnings.append)

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True,
                "mapReady": True,
                "selectedCount": 0,
                "requiredFromPage": 1,
                "seats": seats,
            }
        if expr == flow_module._click_one_seat_js("座位 4排3號"):
            clicks.append("座位 4排3號")
            return {"clicked": True, "before": 0, "after": 1}
        if expr == flow_module._click_seat_next_js(1):
            return {"clicked": True, "selectedCount": 1, "target": 1, "label": "下一步"}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._auto_select_seats() is True
    assert clicks == ["座位 4排3號"]
    assert len(warnings) == 1
    assert "9排9號" in warnings[0]


@pytest.mark.asyncio
async def test_auto_select_seats_clicks_each_seat_then_immediately_continues(monkeypatch):
    bot = _make_bot()
    bot.config.showtimes.manual_seat_selection = False
    seat_one = _seat(10, 1, 0)
    seat_two = _seat(10, 2, 36)
    snapshots = iter(
        [
            {
                "routeOk": True,
                "selectedCount": 0,
                "requiredFromPage": 2,
                "seats": [seat_one, seat_two],
            },
            {
                "routeOk": True,
                "selectedCount": 1,
                "requiredFromPage": 2,
                "seats": [
                    {**seat_one, "selected": True, "available": False},
                    seat_two,
                ],
            },
        ]
    )
    calls: list[str] = []

    async def fake_evaluate(expr: str):
        calls.append(expr)
        if expr == flow_module.READ_SEAT_MAP_JS:
            return next(snapshots)
        if expr == flow_module._click_one_seat_js(seat_one["key"]):
            return {"clicked": True, "before": 0, "after": 1}
        if expr == flow_module._click_one_seat_js(seat_two["key"]):
            return {"clicked": True, "before": 1, "after": 2}
        if expr == flow_module._click_seat_next_js(2):
            return {"clicked": True, "selectedCount": 2, "target": 2, "label": "下一步"}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._auto_select_seats() is False
    assert await bot._auto_select_seats() is True
    assert calls[-1] == flow_module._click_seat_next_js(2)


@pytest.mark.asyncio
async def test_auto_select_seats_accepts_a_pair_selected_by_one_click(monkeypatch):
    bot = _make_bot()
    seat_one = _seat(10, 1, 0)

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True,
                "selectedCount": 0,
                "requiredFromPage": 2,
                "seats": [seat_one, _seat(10, 2, 36)],
            }
        if expr == flow_module._click_one_seat_js(seat_one["key"]):
            return {"clicked": True, "before": 0, "after": 2}
        if expr == flow_module._click_seat_next_js(2):
            return {"clicked": True, "selectedCount": 2, "target": 2, "label": "下一步"}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._auto_select_seats() is True


@pytest.mark.asyncio
async def test_auto_select_seats_rolls_back_and_never_continues_after_overshoot(monkeypatch):
    bot = _make_bot()
    bot.event.ticket_count = 1
    seat = _seat(10, 1, 0, width=68)
    clicks = iter(
        [
            {"clicked": True, "before": 0, "after": 2},
            {"clicked": True, "before": 2, "after": 0},
        ]
    )
    next_calls = 0

    async def fake_evaluate(expr: str):
        nonlocal next_calls
        if expr == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True,
                "selectedCount": 0,
                "requiredFromPage": 1,
                "seats": [seat],
            }
        if expr == flow_module._click_one_seat_js(seat["key"]):
            return next(clicks)
        if expr == flow_module._click_seat_next_js(1):
            next_calls += 1
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._auto_select_seats() is False
    assert next_calls == 0
    assert seat["key"] in bot._seat_blacklist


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
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat_popup)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fake_popup)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert "showtime" in events
    assert "ticket_qty" in events
    assert "manual_seat_wait" in events
    assert "next:concessions" in events


@pytest.mark.asyncio
async def test_transient_confirm_order_resumes_concessions_before_reporting_success(monkeypatch):
    bot = _make_bot(observe_confirmation=True)
    confirm_url = "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"
    concessions_url = "https://www.showtimes.com.tw/ticketing/cart/selectConcessions"
    current_url = confirm_url
    bounced = False
    clock = [0.0]
    next_calls: list[str] = []

    async def fake_wait_page_ready(timeout=1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {"url": current_url}

    async def fake_evaluate(expression):
        nonlocal current_url, bounced
        assert expression == 'String(location.href || "")'
        if not bounced:
            bounced = True
            current_url = concessions_url
        return current_url

    async def fake_next(step_name):
        nonlocal current_url
        assert current_url == concessions_url
        next_calls.append(step_name)
        current_url = confirm_url
        return True

    async def fake_false():
        assert current_url != confirm_url
        return False

    async def fake_sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_false)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_false)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: clock[0])
    )

    assert await bot._run_state_machine() is True
    assert next_calls == ["concessions"]
    assert clock[0] >= 3.2


@pytest.mark.asyncio
async def test_confirm_order_bounce_home_restores_event_captured_in_this_run(monkeypatch):
    bot = _make_bot(observe_confirmation=True)
    event_url = "https://www.showtimes.com.tw/ticketing/selectEvents/91/13018?date=2026-09-15"
    home_url = "https://www.showtimes.com.tw/ticketing?cid=91"
    confirm_url = "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"
    current_url = event_url
    clock = [0.0]
    bounced = False
    restored: list[str] = []

    async def fake_wait_page_ready(timeout=1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        if current_url == home_url and clock[0] > 1:
            bot.request_stop()  # Fail finitely if a transient confirmation leaves us idling.
        return {"url": current_url}

    async def fake_evaluate(expression):
        nonlocal current_url, bounced
        assert expression == 'String(location.href || "")'
        if not bounced:
            bounced = True
            current_url = home_url
        return current_url

    async def fake_showtime():
        nonlocal current_url
        assert current_url == event_url
        current_url = confirm_url
        return True

    async def fake_restore():
        nonlocal current_url
        assert current_url == home_url
        restored.append(bot._target_event_url)
        current_url = bot._target_event_url
        return True

    async def fake_false():
        assert current_url != confirm_url
        return False

    async def fake_true():
        return True

    async def fake_sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_click_showtime", fake_showtime)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fake_restore)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_true)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_false)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_false)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fake_false)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: clock[0])
    )

    assert await bot._run_state_machine() is True
    assert restored == [event_url]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "observed_url,target_url",
    [
        ("https://www.showtimes.com.tw/ticketing", ""),
        ("https://www.showtimes.com.tw/ticketing", "https://example.com/ticketing/selectEvents/91/1"),
        ("https://example.com/ticketing", "https://www.showtimes.com.tw/ticketing/selectEvents/91/1"),
        (
            "https://www.showtimes.com.tw/ticketing/selectEvents/91/2",
            "https://www.showtimes.com.tw/ticketing/selectEvents/91/1",
        ),
    ],
)
async def test_confirm_order_observer_never_guesses_event_restore(monkeypatch, observed_url, target_url):
    bot = _make_bot(observe_confirmation=True)
    bot._target_event_url = target_url

    async def fake_evaluate(expression):
        assert expression == 'String(location.href || "")'
        return observed_url

    async def fake_sleep(_seconds):
        return None

    def fail_restore():
        raise AssertionError("Restore requires a recognized home and this run's captured safe event")

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_queue_event_restore", fail_restore)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)

    assert await bot._wait_for_stable_confirm_order() is False
    assert bot._target_event_url == target_url
    assert bot._event_restore_pending is False


@pytest.mark.asyncio
async def test_confirmation_seen_during_page_ready_enters_observer_without_second_read(monkeypatch):
    bot = _make_bot(observe_confirmation=True)
    read_calls = 0
    observations: list[str] = []

    async def fake_read_state():
        nonlocal read_calls
        read_calls += 1
        assert read_calls == 1, "Do not discard a confirmation snapshot with a second state read"
        return {"url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"}

    async def fake_observer():
        observations.append("observed")
        bot.request_stop()
        return False

    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_wait_for_stable_confirm_order", fake_observer)

    assert await bot._run_state_machine() is False
    assert read_calls == 1
    assert observations == ["observed"]


@pytest.mark.asyncio
async def test_confirm_order_stops_before_any_click_or_dom_action(monkeypatch):
    bot = _make_bot(observe_confirmation=True)
    reports: list[str] = []
    clock = [0.0]
    url_reads: list[float] = []
    sleeps: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {
            "state": "confirm_order",
            "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
        }

    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError(
            "confirmOrder must stop before any DOM, click, reload, or restore action"
        )

    async def fake_evaluate(expression):
        assert expression == 'String(location.href || "")'
        url_reads.append(clock[0])
        return "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot.cdp, "_send", fail_if_called)
    monkeypatch.setattr(bot, "_click_popup_confirm", fail_if_called)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fail_if_called)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fail_if_called, raising=False)
    monkeypatch.setattr(bot, "_click_next_button", fail_if_called)
    monkeypatch.setattr(bot, "_reload_stale_event_page", fail_if_called)
    monkeypatch.setattr(bot, "_reload_stale_seat_page", fail_if_called)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fail_if_called)
    monkeypatch.setattr(bot, "_resume_saved_event_page", fail_if_called)
    monkeypatch.setattr(bot, "_report", reports.append)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: clock[0])
    )

    assert await bot._run_state_machine() is True
    assert clock[0] == pytest.approx(3.0)
    assert len(url_reads) >= 15
    assert all(0 < seconds <= 0.2 for seconds in sleeps)
    assert bot.last_success_info == "Reached ShowTimes confirm order page"
    assert any("Stopped before touching any payment control" in item for item in reports)


@pytest.mark.asyncio
async def test_confirm_order_observation_honors_stop_without_success(monkeypatch):
    bot = _make_bot(observe_confirmation=True)
    clock = [0.0]

    async def fake_wait_page_ready(timeout=1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {"url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"}

    async def stop_during_wait(seconds):
        clock[0] += seconds
        bot.request_stop()

    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("A stopped confirmation observer must not touch the browser")

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", fail_if_called)
    monkeypatch.setattr(bot.cdp, "_send", fail_if_called)
    monkeypatch.setattr(flow_module.asyncio, "sleep", stop_during_wait)
    monkeypatch.setattr(
        flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: clock[0])
    )

    assert await bot._run_state_machine() is False
    assert bot.last_success_info == ""
    assert clock[0] == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_confirm_order_observation_cdp_error_never_enters_reload_recovery(monkeypatch):
    bot = _make_bot(observe_confirmation=True)
    warnings: list[str] = []
    commands: list[str] = []

    async def fake_connect(**_kwargs):
        return SimpleNamespace(url="https://www.showtimes.com.tw/ticketing/cart/confirmOrder")

    async def fake_wait_page_ready(timeout=1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {"url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"}

    async def fail_evaluate(expression):
        assert expression == 'String(location.href || "")'
        raise CDPError("Read failed")

    async def fake_send(method, _params):
        commands.append(method)
        assert method in {"Page.enable", "Emulation.setFocusEmulationEnabled"}

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(bot.cdp, "connect", fake_connect)
    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", fail_evaluate)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr(bot, "_warn", warnings.append)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)

    assert await bot.run() is False
    assert bot._stop_requested is True
    assert bot.last_success_info == ""
    assert commands == ["Page.enable", "Emulation.setFocusEmulationEnabled"]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_concessions_next_is_sent_only_once_while_navigation_is_pending(monkeypatch):
    bot = _make_bot()
    states = iter(
        [
            {
                "state": "select_concessions",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
            },
            {
                "state": "select_concessions",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
            },
            {
                "state": "select_concessions",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    next_calls: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_next(step_name: str):
        next_calls.append(step_name)
        return True

    async def fake_popup():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_popup)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert next_calls == ["concessions"]


@pytest.mark.asyncio
async def test_concessions_next_can_retry_after_bounded_timeout(monkeypatch):
    bot = _make_bot()
    bot._last_state = "select_concessions"
    bot._concessions_next_inflight = True
    bot._concessions_next_started_at = (
        asyncio.get_running_loop().time() - flow_module.CONCESSIONS_NEXT_RETRY_SECONDS - 1
    )
    states = iter(
        [
            {
                "state": "select_concessions",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    next_calls: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_next(step_name: str):
        next_calls.append(step_name)
        return True

    async def fake_popup():
        return False

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_popup)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert next_calls == ["concessions"]


@pytest.mark.asyncio
async def test_ticket_next_waits_full_30_seconds_after_submission_confirmation(monkeypatch):
    bot = _make_bot()
    bot._last_state = "select_ticket_types"
    bot._ticket_quantity_done = True
    bot._ticket_next_inflight = True
    bot._ticket_next_started_at = (
        asyncio.get_running_loop().time() - flow_module.TICKET_NEXT_RETRY_SECONDS - 1
    )
    states = iter(
        [
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    next_calls: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_next(step_name: str):
        next_calls.append(step_name)
        return True

    async def fake_popup():
        return True

    async def fake_no_seat():
        return ""

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert flow_module.TICKET_NEXT_RETRY_SECONDS == 30.0
    assert await bot._run_state_machine() is True
    assert next_calls == []


@pytest.mark.asyncio
async def test_ticket_confirmation_is_clicked_only_once_while_waiting(monkeypatch):
    bot = _make_bot()
    bot._last_state = "select_ticket_types"
    bot._ticket_quantity_done = True
    bot._ticket_next_inflight = True
    bot._ticket_next_started_at = asyncio.get_running_loop().time()
    states = iter(
        [
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    popup_calls = 0

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_popup():
        nonlocal popup_calls
        popup_calls += 1
        return True

    async def fake_no_seat():
        return ""

    async def fail_next(_step_name: str):
        raise AssertionError("Ticket next must not repeat before the timeout")

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat)
    monkeypatch.setattr(bot, "_click_next_button", fail_next)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert popup_calls == 1


@pytest.mark.asyncio
async def test_ticket_next_retries_once_after_30_seconds_without_navigation(monkeypatch):
    bot = _make_bot()
    bot.timing.ticket_next_retry_seconds = 7.5
    bot._last_state = "select_ticket_types"
    bot._ticket_quantity_done = True
    bot._ticket_next_inflight = True
    bot._ticket_next_started_at = (
        asyncio.get_running_loop().time() - bot.timing.ticket_next_retry_seconds - 1
    )
    states = iter(
        [
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    next_calls: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_next(step_name: str):
        next_calls.append(step_name)
        return True

    async def fake_popup():
        return False

    async def fake_no_seat():
        return ""

    async def fake_set_quantity():
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_set_ticket_quantity", fake_set_quantity)
    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert next_calls == ["ticket type"]


@pytest.mark.asyncio
async def test_ticket_no_seat_warning_retries_on_next_configured_scan(monkeypatch):
    bot = _make_bot()
    bot._last_state = "select_ticket_types"
    bot._ticket_quantity_done = True
    bot._ticket_next_inflight = True
    bot._ticket_next_started_at = asyncio.get_running_loop().time()
    states = iter(
        [
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/4759500",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    no_seat_results = iter(["retry-ticket", ""])
    next_calls: list[str] = []
    sleeps: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_no_seat():
        return next(no_seat_results)

    async def fake_next(step_name: str):
        next_calls.append(step_name)
        return True

    async def fake_popup():
        return False

    async def fake_set_quantity():
        return True

    async def fake_sleep(value: float):
        sleeps.append(value)

    monkeypatch.setattr(bot, "_set_ticket_quantity", fake_set_quantity)
    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert next_calls == ["ticket type"]
    assert sleeps == [0.2, 0.2]


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["idle", "no-seat", "timeout"])
async def test_ticket_revalidates_reset_quantity_before_resubmission(monkeypatch, trigger):
    bot = _make_bot()
    bot._last_state = "select_ticket_types"
    bot._ticket_quantity_done = True
    bot._ticket_next_inflight = trigger != "idle"
    bot._ticket_next_started_at = (
        asyncio.get_running_loop().time() - bot.timing.ticket_next_retry_seconds - 1
    )
    bot._ticket_popup_confirmed = trigger != "idle"
    quantity = 0  # The site reset the row without changing the page URL.
    ticket_state = {
        "state": "select_ticket_types",
        "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123",
    }
    states = iter(
        [ticket_state] * (2 if trigger == "no-seat" else 1)
        + [{"state": "confirm_order", "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"}]
    )
    warnings = iter(["retry-ticket", ""] if trigger == "no-seat" else [""])
    calls = []

    async def fake_evaluate(expr):
        nonlocal quantity
        if expr == flow_module.READ_TICKET_ROWS_JS:
            return [{"rowId": "0", "label": "全票", "quantity": quantity}]
        if expr == flow_module._set_ticket_quantity_js(0, 2, "全票"):
            calls.append("restore-quantity")
            quantity = 2
            return {"quantity": quantity, "changed": True}
        raise AssertionError(f"Unexpected page operation: {expr}")

    async def fake_state():
        return next(states)

    async def fake_warning():
        return next(warnings)

    async def fake_next(step):
        assert quantity == 2, "Must restore the requested count before clicking next"
        calls.append(step)
        return True

    async def fake_popup():
        return False

    async def fake_wait(*_args, **_kwargs):
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_read_state", fake_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_warning)
    monkeypatch.setattr(bot, "_click_next_button", fake_next)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_wait)

    assert await bot._run_state_machine() is True
    assert calls == ["restore-quantity", "ticket type"]


@pytest.mark.asyncio
async def test_ticket_no_seat_handler_reports_closed_warning(monkeypatch):
    bot = _make_bot()
    reports: list[str] = []

    async def fake_evaluate(expr: str):
        assert expr == flow_module.READ_NO_SEAT_OK_BUTTON_JS
        return {
            "detected": True,
            "action": "retry-ticket",
            "clicked": True,
            "label": "close",
        }

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_report", reports.append)

    assert await bot._handle_no_seat_if_present() == "retry-ticket"
    assert reports == [
        "Ticket submission found the no-seat warning; closed it and will retry now."
    ]


@pytest.mark.asyncio
async def test_no_seat_popup_on_seat_page_reloads_without_clicking_return(monkeypatch):
    bot = _make_bot()
    bot._seat_checkout_active = True
    bot._event_restore_pending = True
    bot._event_restore_inflight = True
    bot._event_restore_started_at = 123.0
    calls = []

    async def fake_evaluate(expr: str):
        calls.append(expr)
        if expr == flow_module.READ_NO_SEAT_OK_BUTTON_JS:
            return {
                "detected": True,
                "action": "reload-seat",
                "label": "返回選擇場次",
            }
        if expr == flow_module.RELOAD_SELECT_SEATS_JS:
            return {"scheduled": True, "reason": "seat-refresh"}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    result = await bot._handle_no_seat_if_present()

    assert result == "reload-seat"
    assert calls == [
        flow_module.READ_NO_SEAT_OK_BUTTON_JS,
        flow_module.RELOAD_SELECT_SEATS_JS,
    ]
    assert bot._event_restore_pending is False
    assert bot._event_restore_inflight is False
    assert bot._event_restore_started_at == 0.0
    assert bot._seat_checkout_active is True


@pytest.mark.asyncio
async def test_no_seat_page_can_reload_repeatedly_without_a_retry_cap(monkeypatch):
    bot = _make_bot()
    reloads = 0

    async def fake_evaluate(expr: str):
        nonlocal reloads
        if expr == flow_module.READ_NO_SEAT_OK_BUTTON_JS:
            return {"detected": True, "action": "reload-seat"}
        if expr == flow_module.RELOAD_SELECT_SEATS_JS:
            reloads += 1
            return {"scheduled": True, "reason": "seat-refresh"}
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    for _ in range(100):
        assert await bot._handle_no_seat_if_present() == "reload-seat"

    assert reloads == 100


def test_no_seat_popup_branches_to_reload_before_clicking_action_button():
    script = flow_module.READ_NO_SEAT_OK_BUTTON_JS

    assert 'action: "reload-seat"' in script
    assert script.index('action: "reload-seat"') < script.index("best.node.click()")


def test_no_seat_popup_on_ticket_page_closes_without_returning_to_events():
    script = flow_module.READ_NO_SEAT_OK_BUTTON_JS

    assert "isTicketPage" in script
    assert "nearTopRight" in script
    assert "Number(right.nearTopRight) - Number(left.nearTopRight)" in script
    assert 'action: "retry-ticket"' in script
    assert script.index('action: "retry-ticket"') < script.index("let best = null")


@pytest.mark.parametrize(
    "marker",
    [
        r"\u5ea7\u4f4d\u5df2\u6eff",  # 座位已滿
        r"\u5df2\u6eff\u5ea7",  # 已滿座
        r"\u76ee\u524d\u6c92\u6709\u53ef\u9078\u5ea7\u4f4d",  # 目前沒有可選座位
        r"\u66ab\u6642\u9396\u5b9a",  # 暫時鎖定
        r"\u672c\u5834\u6b21\u5df2\u552e\u5b8c",  # 本場次已售完
        r"\u8ca9\u552e\u5b8c\u7562",  # 販售完畢
        r"\u8ca9\u8ce3\u5b8c\u7562",  # 販賣完畢
        r"\u91cd\u65b0\u9078\u53d6\u7968\u7a2e",  # 重新選取票種
        "sold out",
    ],
)
def test_no_seat_popup_recognizes_sold_out_copy(marker: str):
    assert marker in flow_module.READ_NO_SEAT_OK_BUTTON_JS


def test_generic_popup_does_not_dismiss_seat_lock_failures():
    assert "seatFailure" in flow_module.READ_POPUP_CONFIRM_BUTTON_JS
    assert "座位保留失敗" in flow_module.READ_POPUP_CONFIRM_BUTTON_JS


def test_seat_map_readiness_waits_for_hydration_or_rendered_map_chrome():
    script = flow_module.READ_SEAT_MAP_JS

    assert 'data-slot="skeleton"' in script
    assert "mapChromeReady" in script
    assert '"可選", "已選", "已售出", "銀幕"' in script
    assert "const mapReady = !skeletonVisible &&" in script
    assert 'phase: mapReady ? "ready"' in script


@pytest.mark.asyncio
async def test_no_seat_popup_reloads_and_stays_in_same_seat_checkout(monkeypatch):
    bot = _make_bot()
    event_url = "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    states = iter(
        [
            {"state": "select_events", "url": event_url},
            {"state": "select_seats", "url": "https://www.showtimes.com.tw/ticketing/cart/selectSeats"},
            {"state": "confirm_order", "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"},
        ]
    )
    no_seat_results = iter(["", "reload-seat"])
    sleeps: list[float] = []
    clicks: list[str] = []
    navigations: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_no_seat_popup():
        return next(no_seat_results)

    async def fake_popup():
        return False

    async def fake_presale():
        return False

    async def fake_wait_sale():
        return True

    async def fake_click_showtime():
        clicks.append("showtime")
        return True

    async def fake_manual_seat_selection():
        return True

    async def fake_sleep(value: float):
        sleeps.append(value)

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat_popup)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_popup)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fake_presale, raising=False)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_wait_sale)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr(bot, "_wait_manual_seat_selection", fake_manual_seat_selection)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    result = await bot._run_state_machine()

    assert result is True
    assert clicks == ["showtime"]
    assert navigations == []
    assert flow_module.SEAT_STALE_REFRESH_SECONDS in sleeps


@pytest.mark.asyncio
@pytest.mark.parametrize("home_state", ["unknown", "select_events"])
async def test_expired_seat_checkout_home_restores_saved_event_immediately(
    monkeypatch, home_state
):
    bot = _make_bot()
    event_url = "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    bot._target_event_url = event_url
    states = iter(
        [
            {
                "state": "select_seats",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectSeats",
            },
            {
                "state": home_state,
                "url": "https://www.showtimes.com.tw/ticketing",
            },
            {
                "state": "select_events",
                "url": event_url,
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    navigations: list[str] = []
    clicks: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_false():
        return False

    async def fake_true():
        return True

    async def fake_navigate():
        navigations.append(bot._target_event_url)
        return True

    async def fake_click_showtime():
        clicks.append("showtime")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_false)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_false)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fake_false)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_true)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fake_navigate)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr(bot, "_wait_manual_seat_selection", fake_true)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert navigations == [event_url]
    assert clicks == ["showtime"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.showtimes.com.tw/ticketing", True),
        ("https://showtimes.com.tw/ticketing/?cid=91", True),
        ("http://www.showtimes.com.tw/ticketing", False),
        ("https://www.showtimes.com.tw:443/ticketing", True),
        ("https://www.showtimes.com.tw:444/ticketing", False),
        ("https://example.com/ticketing", False),
        ("https://www.showtimes.com.tw/ticketing/cart/confirmOrder", False),
        ("https://www.showtimes.com.tw/ticketing/selectEvents/91/12956", False),
    ],
)
def test_showtimes_ticketing_home_url_is_strictly_validated(url: str, expected: bool):
    assert flow_module._is_showtimes_ticketing_home_url(url) is expected


def test_saved_event_navigation_js_blocks_every_active_checkout_route():
    script = flow_module.NAVIGATE_TO_EVENT_JS_TEMPLATE

    for route in ["selectTicketTypes", "selectSeats", "selectConcessions", "confirmOrder"]:
        assert route in script
    assert "checkout-active" in script
    assert script.index("checkout-active") < script.index("location.assign")


@pytest.mark.asyncio
async def test_unrelated_unknown_route_after_seat_does_not_restore(monkeypatch):
    bot = _make_bot()
    bot._target_event_url = (
        "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    )
    states = iter(
        [
            {
                "state": "select_seats",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectSeats",
            },
            {
                "state": "unknown",
                "url": "https://www.showtimes.com.tw/movie/detail/12956",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_false():
        return False

    async def fake_true():
        return True

    async def fail_navigate():
        raise AssertionError("an unrelated route must never trigger automatic navigation")

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_false)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_false)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fail_navigate)
    monkeypatch.setattr(bot, "_wait_manual_seat_selection", fake_true)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert bot._event_restore_pending is False


@pytest.mark.asyncio
async def test_sold_out_event_popup_restores_when_button_returns_to_home(monkeypatch):
    bot = _make_bot()
    event_url = "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956?date="
    states = iter(
        [
            {"state": "select_events", "url": event_url},
            {"state": "unknown", "url": "https://www.showtimes.com.tw/ticketing?cid=91"},
            {
                "state": "select_events",
                "url": (
                    "https://www.showtimes.com.tw/ticketing/selectEvents/91/12956/"
                    "?date=2026-08-29"
                ),
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        ]
    )
    no_seat_results = iter(["dismiss-event", ""])
    navigations: list[str] = []
    clicks: list[str] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return next(states)

    async def fake_no_seat_popup():
        return next(no_seat_results)

    async def fake_false():
        return False

    async def fake_true():
        return True

    async def fake_navigate():
        navigations.append(bot._target_event_url)
        return True

    async def fake_reload():
        return False

    async def fake_click_showtime():
        clicks.append("showtime")
        return True

    async def fake_sleep(_value: float):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fake_no_seat_popup)
    monkeypatch.setattr(bot, "_click_popup_confirm", fake_false)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fake_false)
    monkeypatch.setattr(bot, "_wait_for_sale_window", fake_true)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fake_navigate)
    monkeypatch.setattr(bot, "_reload_stale_event_page", fake_reload)
    monkeypatch.setattr(bot, "_click_showtime", fake_click_showtime)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert navigations == [event_url]
    assert clicks == ["showtime"]


@pytest.mark.asyncio
async def test_empty_seat_map_is_reloaded_instead_of_rescanning_stale_dom(monkeypatch):
    bot = _make_bot()
    bot.config.showtimes.manual_seat_selection = False
    bot._seat_unavailable_since = asyncio.get_running_loop().time() - 10
    reloads: list[str] = []

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True,
                "mapReady": True,
                "selectedCount": 0,
                "requiredFromPage": 2,
                "seats": [
                    {
                        "key": "座位 1 排 1 號",
                        "row": 1,
                        "number": 1,
                        "selected": False,
                        "disabled": True,
                        "available": False,
                    }
                ],
            }
        return None

    async def fake_reload():
        reloads.append("seat-page")
        return True

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_reload_stale_seat_page", fake_reload, raising=False)

    assert await bot._auto_select_seats() is False
    assert reloads == ["seat-page"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "loading"),
    [("loading", True), ("mounting", False)],
)
async def test_unhydrated_seat_map_waits_without_reloading(monkeypatch, phase, loading):
    bot = _make_bot()
    bot.config.showtimes.manual_seat_selection = False
    bot._seat_unavailable_since = asyncio.get_running_loop().time() - 10
    reloads: list[str] = []

    async def fake_evaluate(expr: str):
        if expr == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True,
                "mapReady": False,
                "loading": loading,
                "phase": phase,
                "selectedCount": 0,
                "requiredFromPage": 2,
                "seats": [],
            }
        return None

    async def fake_reload():
        reloads.append("seat-page")
        return True

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot, "_reload_stale_seat_page", fake_reload)

    assert await bot._auto_select_seats() is False
    assert reloads == []
    assert bot._seat_unavailable_since == 0.0


def _stalling_run(monkeypatch, bot, stalls, *, reload_works=True):
    """bot.run() whose state machine stalls at the given clock times, then succeeds."""
    commands: list[str] = []
    clock = [0.0]
    times = iter(stalls)

    async def fake_connect(**_kwargs):
        commands.append("connect")
        return SimpleNamespace(url="https://www.showtimes.com.tw/ticketing/selectEvents/0/1", title="")

    async def fake_close():
        commands.append("close")

    async def fake_send(method, _params=None):
        commands.append(method)
        if method == "Page.reload" and not reload_works:
            raise CDPError("WebSocket closed")
        return {}

    async def fake_state_machine():
        at = next(times, None)
        if at is None:
            return True
        clock[0] = at
        raise CDPError("CDP command timed out: Runtime.evaluate")

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(bot.cdp, "connect", fake_connect)
    monkeypatch.setattr(bot.cdp, "close", fake_close)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr(bot, "_run_state_machine", fake_state_machine)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: clock[0]))
    return commands


@pytest.mark.asyncio
async def test_first_cdp_stalls_reconnect_without_reloading_the_page(monkeypatch):
    bot = _make_bot()
    commands = _stalling_run(monkeypatch, bot, [100.0, 106.0])

    assert await bot.run() is True
    assert "Page.reload" not in commands, "a reload gives up the request the site is working on"
    assert commands.count("connect") == 3
    # Every new connection has to switch the covered-window protection on again.
    assert commands.count("Emulation.setFocusEmulationEnabled") == 3
    assert "Page.handleJavaScriptDialog" not in commands


@pytest.mark.asyncio
@pytest.mark.parametrize("reload_works, connects", [(True, 3), (False, 4)])
async def test_third_cdp_stall_in_a_row_reloads_and_a_fourth_stops(monkeypatch, reload_works, connects):
    bot = _make_bot()
    commands = _stalling_run(monkeypatch, bot, [100.0, 106.0, 112.0], reload_works=reload_works)
    assert await bot.run() is True
    assert commands.count("Page.reload") == 1
    assert commands.count("connect") == connects

    bot = _make_bot()
    _stalling_run(monkeypatch, bot, [100.0, 106.0, 112.0, 118.0])
    assert await bot.run() is False


@pytest.mark.asyncio
async def test_cdp_stalls_far_apart_do_not_add_up(monkeypatch):
    bot = _make_bot()
    commands = _stalling_run(monkeypatch, bot, [100.0, 1000.0, 2000.0, 3000.0, 4000.0])
    assert await bot.run() is True
    assert "Page.reload" not in commands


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
