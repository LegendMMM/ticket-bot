"""Per-step timing knobs: bounds, plumbing, and the flow paths that use them."""
from __future__ import annotations

import pytest

import ticket_bot.vieshow_takeover_v3.flow as flow_module
from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.vieshow_takeover_v3.flow import VieShowTakeoverV3
from ticket_bot.vieshow_takeover_v3.timing import KNOBS, VieShowTiming, clamp, timing_from_settings
from ticket_bot.web import app as app_module
from ticket_bot.web.runtime import build_runtime_objects


def _bot(timing: VieShowTiming | None = None) -> VieShowTakeoverV3:
    return VieShowTakeoverV3(AppConfig(), EventConfig(name="t", platform="vieshow", url="x"), timing=timing)


def test_defaults_match_the_dataclass():
    defaults = VieShowTiming()
    for knob in KNOBS:
        assert getattr(defaults, knob.key) == knob.default
        assert knob.minimum <= knob.default <= knob.maximum


def test_values_are_clamped_so_a_typo_cannot_flood_requests():
    assert clamp("showtime_retry", 0) == 0.5
    assert clamp("presale_refresh", "0.1") == 1.0
    assert clamp("seat_refresh", 999) == 30.0
    assert clamp("rules_retry", "abc") == 0.1
    assert clamp("continue_no_nav", float("nan")) == 0.6


def test_timing_from_settings_reads_prefixed_keys_and_blank_means_default():
    timing = timing_from_settings({"timing_showtime_retry": "0.7", "timing_presale_refresh": "", "ticket_count": 2})
    assert timing.showtime_retry == 0.7
    assert timing.presale_refresh == 5.0
    assert timing.changed() == {"showtime_retry": 0.7}


def test_site_error_backoff_doubles_up_to_thirty_seconds():
    timing = VieShowTiming(site_error_backoff=4.0)
    assert [timing.site_error_delay(n) for n in range(5)] == [4.0, 8.0, 16.0, 30.0, 30.0]
    assert VieShowTiming(site_error_backoff=45.0).site_error_delay(3) == 45.0


def test_runtime_spec_carries_timing_from_the_console():
    spec = build_runtime_objects({"mode": "takeover", "takeover": True, "ticket_count": 1,
                                  "timing_continue_no_nav": "0.4"})
    assert spec.timing.continue_no_nav == 0.4


def test_console_saves_timing_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_is_local_port_open", lambda port: False)
    client = app_module.create_app(str(tmp_path / "config.yaml")).test_client()
    client.put("/api/settings", json={"settings": {"timing_seat_refresh": "0.8"}})
    assert client.get("/api/settings").get_json()["settings"]["timing_seat_refresh"] == "0.8"
    page = client.get("/").get_data(as_text=True)
    assert all(f'id="timing_{knob.key}"' in page for knob in KNOBS)


@pytest.mark.asyncio
async def test_rules_step_never_presses_continue_on_an_unticked_box(monkeypatch):
    bot = _bot(VieShowTiming(rules_retry=0.25))
    events: list[str] = []

    async def agree():
        events.append("agree")
        return False

    async def press():
        events.append("continue")
        return True

    async def fake_sleep(seconds):
        events.append(f"sleep:{seconds}")

    monkeypatch.setattr(bot, "_click_rules_agree", agree)
    monkeypatch.setattr(bot, "_click_rules_continue", press)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    assert await bot._agree_rules_then_continue() is False
    assert events == ["agree", "sleep:0.25"]


@pytest.mark.asyncio
async def test_navigation_state_detects_new_document_unloading_and_idle(monkeypatch):
    bot = _bot()
    replies = iter([
        {"token": "vs9", "nav": False, "busy": False, "ready": "complete"},
        {"token": "vs1", "nav": True, "busy": False, "ready": "complete"},
        {"token": "vs1", "nav": False, "busy": True, "ready": "complete"},
        {"token": "vs1", "nav": False, "busy": False, "ready": "complete"},
    ])

    async def evaluate(_expr):
        return next(replies)

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    assert [await bot._navigation_state("vs1") for _ in range(4)] == ["new", "busy", "busy", "idle"]

    async def broken(_expr):
        raise RuntimeError("Execution context was destroyed")

    monkeypatch.setattr(bot.cdp, "evaluate", broken)
    assert await bot._navigation_state("vs1") == "busy"


@pytest.mark.asyncio
async def test_each_page_change_logs_how_long_the_step_took(monkeypatch):
    bot = _bot()
    reports: list[str] = []
    bot.set_status_callback(reports.append)
    clock = [10.0]

    class FakeLoop:
        def time(self):
            return clock[0]

    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: FakeLoop())
    bot._first_click_at = 10.0  # noqa: SLF001
    bot._report_step_time("", "ticket_showtime")
    clock[0] = 10.84
    bot._report_step_time("ticket_showtime", "booking_rules")
    clock[0] = 13.0
    bot._report_step_time("booking_rules", "order_confirm")
    assert reports == ["⏱ 場次 → 訂票規定：0.84 秒", "⏱ 訂票規定 → 付款頁：2.16 秒", "⏱ 從點場次到付款頁共 3.00 秒"]


def test_network_requests_after_a_click_count_as_busy(monkeypatch):
    bot = _bot()
    clock = [100.0]

    class FakeLoop:
        def time(self):
            return clock[0]

    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: FakeLoop())
    bot._on_cdp_event({"method": "Network.requestWillBeSent", "params": {"requestId": "old", "type": "XHR"}})
    clock[0] = 101.0
    assert bot._requests_in_flight_since(101.0) is False  # started before the click
    bot._on_cdp_event({"method": "Network.requestWillBeSent", "params": {"requestId": "img", "type": "Image"}})
    assert bot._requests_in_flight_since(101.0) is False  # images do not count
    bot._on_cdp_event({"method": "Network.requestWillBeSent", "params": {"requestId": "post", "type": "Document"}})
    assert bot._requests_in_flight_since(101.0) is True
    bot._on_cdp_event({"method": "Network.loadingFinished", "params": {"requestId": "post"}})
    assert bot._requests_in_flight_since(101.0) is False
    bot._on_cdp_event({"method": "Network.requestWillBeSent", "params": {"requestId": "hang", "type": "Fetch"}})
    clock[0] = 120.0
    assert bot._requests_in_flight_since(101.0) is False  # stale request forgotten


@pytest.mark.asyncio
async def test_rules_box_is_clicked_as_an_element_without_scrolling(monkeypatch):
    bot = _bot()
    calls: list[str] = []
    reads = iter([
        [{"checked": False, "x": 300, "y": 2400, "path": "html > body > input:nth-of-type(1)"}],  # below the fold
        [{"checked": True, "x": 300, "y": 2400, "path": "html > body > input:nth-of-type(1)"}],
    ])

    async def evaluate(expr):
        if expr is flow_module.READ_CHECKBOXES_JS:
            calls.append("read")
            return next(reads)
        raise AssertionError(expr)

    async def click(x, y, path=""):
        calls.append(f"click:{path}")

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    monkeypatch.setattr(bot, "_move_and_click", click)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    assert await bot._click_rules_agree() is True
    assert calls == ["read", "click:html > body > input:nth-of-type(1)", "read"]
    assert "scrollIntoView" not in flow_module.READ_CHECKBOXES_JS


@pytest.mark.asyncio
async def test_click_uses_the_element_not_screen_coordinates(monkeypatch):
    """A 428 px tall window put the 15:30 button at y=485, outside the window:
    mouse events there hit nothing. The element is clicked directly instead."""
    bot = _bot()
    evaluated: list[str] = []
    mouse: list[str] = []

    async def evaluate(expr):
        evaluated.append(expr)
        return True

    async def dispatch(kind, x, y, **kwargs):
        mouse.append(kind)

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    monkeypatch.setattr(bot.cdp, "dispatch_mouse_event", dispatch)
    await bot._move_and_click(69, 485, "html > body > a:nth-of-type(3)")
    assert mouse == []
    assert len(evaluated) == 1 and "el.click()" in evaluated[0] and "a:nth-of-type(3)" in evaluated[0]


@pytest.mark.asyncio
async def test_click_falls_back_to_coordinates_only_when_the_element_is_gone(monkeypatch):
    bot = _bot()
    mouse: list[str] = []

    async def gone(expr):
        return False

    async def dispatch(kind, x, y, **kwargs):
        mouse.append(kind)

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(bot.cdp, "evaluate", gone)
    monkeypatch.setattr(bot.cdp, "dispatch_mouse_event", dispatch)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    await bot._move_and_click(10, 20, "html > body > a:nth-of-type(9)")
    assert mouse == ["mouseMoved", "mousePressed", "mouseReleased"]

    async def torn_down(expr):
        raise RuntimeError("Execution context was destroyed")  # the click navigated away

    mouse.clear()
    monkeypatch.setattr(bot.cdp, "evaluate", torn_down)
    await bot._move_and_click(10, 20, "html > body > a:nth-of-type(9)")
    assert mouse == []  # never a second click


def test_every_click_finder_reports_an_element_path():
    for name in ("READ_SHOWTIME_OPTIONS_JS", "READ_CHECKBOXES_JS", "READ_BOOKING_OPTION_CARD_JS",
                 "READ_PRIMARY_CONTINUE_BUTTON_JS", "READ_NO_SEAT_OK_BUTTON_JS", "READ_SEAT_INVENTORY_JS"):
        js = getattr(flow_module, name)
        assert "pathOf" in js and "scrollIntoView" not in js, name


def test_fallback_tick_never_unticks_the_box():
    js = flow_module.TICK_FIRST_CHECKBOX_JS
    assert "checked = true" not in js and "dispatchEvent" not in js
    assert "if (!node.checked) node.click()" in js


def test_cdp_engine_hands_protocol_events_to_the_listener():
    import asyncio
    import json

    from ticket_bot.browser.cdp_takeover import CDPTakeoverEngine

    class FakeWS:
        def __init__(self):
            self.queue = [json.dumps({"method": "Network.requestWillBeSent", "params": {"requestId": "1"}}),
                          json.dumps({"id": 1, "result": {"ok": True}})]

        async def send_text(self, _text):
            return None

        async def recv_text(self):
            return self.queue.pop(0)

    engine = CDPTakeoverEngine()
    engine._ws = FakeWS()  # noqa: SLF001
    seen = []
    engine.event_listener = seen.append
    assert asyncio.run(engine._send("Runtime.evaluate")) == {"ok": True}  # noqa: SLF001
    assert seen and seen[0]["method"] == "Network.requestWillBeSent"


class _Clock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now


async def _run_wait(monkeypatch, states, start_timeout=1.0, finish_timeout=8.0):
    """Drive _wait_navigation with a scripted sequence of navigation states."""
    bot = _bot()
    clock = _Clock()
    seen = iter(states)
    calls = []

    async def navigation_state(token, since=None):
        state = next(seen, states[-1])
        calls.append(state)
        return state

    async def fake_sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(bot, "_navigation_state", navigation_state)
    result = await bot._wait_navigation("vs1", start_timeout, since=0.0, finish_timeout=finish_timeout)
    return result, clock.now, calls


@pytest.mark.asyncio
async def test_wait_navigation_waits_for_the_new_page_not_just_the_start(monkeypatch):
    # Starts leaving, stays on the old page for a while, then the new page arrives.
    result, elapsed, calls = await _run_wait(monkeypatch, ["idle", "busy"] + ["busy"] * 30 + ["new"])
    assert result is True
    assert calls[-1] == "new" and elapsed > 1.0  # did not give up when the start window passed


@pytest.mark.asyncio
async def test_wait_navigation_gives_up_quickly_when_the_click_did_nothing(monkeypatch):
    result, elapsed, _ = await _run_wait(monkeypatch, ["idle"], start_timeout=1.0)
    assert result is False and 1.0 <= elapsed < 1.2


@pytest.mark.asyncio
async def test_wait_navigation_caps_a_navigation_that_never_lands(monkeypatch):
    result, elapsed, _ = await _run_wait(monkeypatch, ["busy"], finish_timeout=8.0)
    assert result is False and 8.0 <= elapsed < 8.2


@pytest.mark.asyncio
async def test_showtime_is_not_clicked_again_while_its_navigation_is_in_flight(monkeypatch):
    """Regression: the old page stays 'complete' until the response arrives; the
    bot used to see it, click again and abort the navigation (35 clicks)."""
    bot = _bot()
    clock = _Clock()
    clicks = []
    states = iter(["busy"] * 20 + ["new"])
    pages = iter([
        {"state": "ticket_showtime", "url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?movie=1"},
        {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/OrderConfirm"},
    ])

    async def ready(timeout):
        return next(pages)

    async def click():
        clicks.append(clock.now)
        return True

    async def navigation_state(token, since=None):
        return next(states, "new")

    async def nothing(*_args, **_kwargs):
        return False

    async def sale_open():
        return True

    async def arm():
        return "vs1"

    async def fake_sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_wait_for_sale_window", sale_open)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", nothing)
    monkeypatch.setattr(bot, "_close_dialog_if_present", nothing)
    monkeypatch.setattr(bot, "_arm_navigation_probe", arm)
    monkeypatch.setattr(bot, "_click_showtime", click)
    monkeypatch.setattr(bot, "_navigation_state", navigation_state)
    assert await bot._run_state_machine() is True
    assert len(clicks) == 1


@pytest.mark.asyncio
async def test_seat_gap_popup_alerts_discord_only_once_per_run(monkeypatch):
    bot = _bot()
    bot.event.ticket_count = 1
    alerts: list[tuple[str, str]] = []

    async def alert(status, details=""):
        alerts.append((status, details))

    bot.set_alert_callback(alert)
    seat = {"state": "seat_selection", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/SelectSeats"}
    pages = iter([seat, seat, seat, {"state": "order_confirm", "url": "https://sales.vscinemas.com.tw/LiveTicketT2/Home/OrderConfirm"}])
    gap_checks: list[int] = []

    async def ready(timeout):
        return next(pages)

    async def evaluate(expr):
        if expr is flow_module.READ_SEAT_GAP_POPUP_JS:
            gap_checks.append(1)
            return f"{flow_module.SEAT_GAP_PATTERN} OK"
        raise AssertionError(expr[:60])

    async def inventory():
        return {"ready": True, "selectedCount": 1, "availableCount": 10, "selectedSeats": ["C排 28號"]}

    async def no(*_a, **_k):
        return False

    async def yes(*_a, **_k):
        return True

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    monkeypatch.setattr(bot, "_read_seat_inventory", inventory)
    monkeypatch.setattr(bot, "_click_no_seat_ok_if_present", no)
    monkeypatch.setattr(bot, "_continue_pending", no)
    monkeypatch.setattr(bot, "_click_continue_tracked", yes)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    assert await bot._run_state_machine() is True
    assert len(alerts) == 1
    status, details = alerts[0]
    assert "選位" in status and "C排 28號" in details and flow_module.SEAT_GAP_PATTERN in details
    assert len(gap_checks) == 1  # once alerted, the page is not even re-checked


@pytest.mark.asyncio
async def test_a_failing_alert_never_breaks_the_flow():
    bot = _bot()
    reports: list[str] = []
    bot.set_status_callback(reports.append)

    async def boom(status, details=""):
        raise RuntimeError("discord down")

    bot.set_alert_callback(boom)
    assert await bot._alert_once("seat_gap", "選位被威秀擋下", "詳情") is False
    assert await bot._alert_once("seat_gap", "選位被威秀擋下", "詳情") is False
    assert sum("提醒送出失敗" in r for r in reports) == 1
