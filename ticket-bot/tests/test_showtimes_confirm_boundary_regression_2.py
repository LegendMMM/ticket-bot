from __future__ import annotations

from types import SimpleNamespace

import pytest

from ticket_bot.config import AppConfig, EventConfig, SessionConfig
import ticket_bot.showtimes_takeover.flow as flow_module
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow


CONFIRM_ORDER_URL = "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"


def _make_bot() -> ShowtimesTakeoverFlow:
    cfg = AppConfig()
    cfg.showtimes.takeover.enabled = True
    cfg.showtimes.takeover.cdp_url = "http://127.0.0.1:9333"
    cfg.showtimes.takeover.page_url_substring = "showtimes.com.tw/ticketing"
    event = EventConfig(
        name="ShowTimes confirm boundary",
        platform="showtimes",
        url="https://www.showtimes.com.tw/ticketing",
        ticket_count=1,
    )
    return ShowtimesTakeoverFlow(cfg, event, session=SessionConfig())


def test_confirm_order_submission_and_payment_helpers_do_not_exist():
    assert not hasattr(flow_module, "CLICK_CONFIRM_ORDER_SUBMIT_JS")
    assert not hasattr(flow_module, "CONFIRM_SUBMIT_TIMEOUT_SECONDS")
    assert not hasattr(flow_module, "PAYMENT_GATEWAY_POLL_SECONDS")
    assert not hasattr(ShowtimesTakeoverFlow, "_click_confirm_order_submit")
    assert not hasattr(ShowtimesTakeoverFlow, "_wait_for_payment_gateway")


def test_page_state_script_returns_confirm_order_before_reading_document_body():
    script = flow_module.READ_PAGE_STATE_JS
    confirm_return = 'return { state: "confirm_order", url, readyState };'

    assert script.index("const url") < script.index(confirm_return)
    assert script.index(confirm_return) < script.index("document.body")


@pytest.mark.asyncio
async def test_page_ready_wait_exits_immediately_on_loading_confirm_order(monkeypatch):
    bot = _make_bot()
    reads = 0

    async def fake_read_state():
        nonlocal reads
        reads += 1
        return {
            "state": "confirm_order",
            "url": CONFIRM_ORDER_URL,
            "readyState": "loading",
        }

    async def fail_sleep(_seconds: float):
        raise AssertionError("confirmOrder must not wait for document readiness")

    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fail_sleep)

    await bot._wait_page_ready(timeout=1.0)
    assert reads == 1


@pytest.mark.parametrize(
    "script",
    [
        flow_module.READ_POPUP_CONFIRM_BUTTON_JS,
        flow_module.READ_NO_SEAT_OK_BUTTON_JS,
        flow_module.RELOAD_SELECT_SEATS_JS,
        flow_module.RELOAD_SELECT_EVENTS_JS,
        flow_module.NAVIGATE_TO_EVENT_JS_TEMPLATE,
        flow_module.READ_NEXT_BUTTON_JS,
    ],
)
def test_every_generic_action_script_guards_the_confirm_order_route(script: str):
    assert "confirmorder" in script.lower()


@pytest.mark.asyncio
async def test_confirm_order_is_terminal_before_every_action_handler(monkeypatch):
    bot = _make_bot()
    clock = [0.0]
    url_reads: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {"state": "confirm_order", "url": CONFIRM_ORDER_URL}

    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("confirmOrder must be terminal before all browser actions")

    async def read_url_only(expression):
        assert expression == 'String(location.href || "")'
        url_reads.append(clock[0])
        return CONFIRM_ORDER_URL

    async def fake_sleep(seconds):
        assert 0 < seconds <= 0.2
        clock[0] += seconds

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot.cdp, "evaluate", read_url_only)
    monkeypatch.setattr(bot.cdp, "_send", fail_if_called)
    monkeypatch.setattr(bot, "_resume_saved_event_page", fail_if_called)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fail_if_called)
    monkeypatch.setattr(bot, "_click_popup_confirm", fail_if_called)
    monkeypatch.setattr(bot, "_dismiss_presale_if_present", fail_if_called)
    monkeypatch.setattr(bot, "_click_next_button", fail_if_called)
    monkeypatch.setattr(bot, "_reload_stale_event_page", fail_if_called)
    monkeypatch.setattr(bot, "_reload_stale_seat_page", fail_if_called)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fail_if_called)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: clock[0])
    )

    assert await bot._run_state_machine() is True
    assert clock[0] == pytest.approx(3.0)
    assert len(url_reads) >= 15
    assert bot.last_success_info == "Reached ShowTimes confirm order page"
