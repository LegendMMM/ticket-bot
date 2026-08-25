from __future__ import annotations

import pytest

from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.config import AppConfig, EventConfig, SessionConfig
import ticket_bot.showtimes_takeover.flow as flow_module
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow


CONFIRM_ORDER_URL = "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"
CONCESSIONS_URL = "https://www.showtimes.com.tw/ticketing/cart/selectConcessions"
EXTERNAL_PAYMENT_URL = "https://secure-gateway.example.test/payment/session-123"


def _make_bot() -> ShowtimesTakeoverFlow:
    cfg = AppConfig()
    cfg.showtimes.takeover.enabled = True
    cfg.showtimes.takeover.cdp_url = "http://127.0.0.1:9333"
    cfg.showtimes.takeover.page_url_substring = "showtimes.com.tw/ticketing"
    cfg.showtimes.skip_concessions = True
    event = EventConfig(
        name="ShowTimes payment boundary",
        platform="showtimes",
        url="https://www.showtimes.com.tw/ticketing",
        ticket_count=1,
    )
    return ShowtimesTakeoverFlow(cfg, event, session=SessionConfig())


def _escaped_js_label(label: str) -> str:
    return "".join(f"\\u{ord(character):04x}" for character in label)


def _assert_script_contains_label(script: str, label: str) -> None:
    assert label in script or _escaped_js_label(label) in script.lower()


def test_confirm_submit_script_requires_exact_other_credit_card_option_and_one_shot_flag():
    script = flow_module.CLICK_CONFIRM_ORDER_SUBMIT_JS

    _assert_script_contains_label(script, "其他信用卡付款")
    _assert_script_contains_label(script, "使用信用卡線上付款")
    assert "confirmOrder" in script
    assert "paymentOptions.length !== 1" in script
    assert "window.__showtimesBotOtherCreditCardStarted" in script
    assert script.index("confirmOrder") < script.index("paymentOptions")
    assert script.index("paymentOptions") < script.rindex(".click()")
    assert script.index("window.__showtimesBotOtherCreditCardStarted = true") < script.rindex(
        ".click()"
    )


def test_confirm_submit_requires_an_officially_valid_receipt_without_choosing_one():
    script = flow_module.CLICK_CONFIRM_ORDER_SUBMIT_JS

    _assert_script_contains_label(script, "發票選項")
    _assert_script_contains_label(script, "手機載具")
    _assert_script_contains_label(script, "捐贈發票")
    _assert_script_contains_label(script, "點擊設定")
    assert 'classList.contains("border-brand-500")' in script
    assert 'classList.contains("border-rose-500")' in script
    assert 'action: "receipt-required"' in script
    assert "paperOptions[0].click()" not in script


@pytest.mark.asyncio
async def test_click_confirm_order_submit_is_one_shot_across_repeated_calls(monkeypatch):
    bot = _make_bot()
    evaluations: list[str] = []

    async def fake_evaluate(expression: str):
        evaluations.append(expression)
        return {"action": "submitted", "method": "other-credit-card"}

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._click_confirm_order_submit() == "submitted"
    assert await bot._click_confirm_order_submit() == "already-started"
    assert evaluations == [flow_module.CLICK_CONFIRM_ORDER_SUBMIT_JS]


@pytest.mark.asyncio
async def test_receipt_gate_does_not_arm_order_submission_until_receipt_is_valid(monkeypatch):
    bot = _make_bot()
    responses = iter(
        (
            {"action": "receipt-required"},
            {"action": "submitted", "method": "other-credit-card"},
        )
    )
    evaluations = 0

    async def fake_evaluate(_expression: str):
        nonlocal evaluations
        evaluations += 1
        return next(responses)

    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._click_confirm_order_submit() == "receipt-required"
    assert bot._confirm_submit_inflight is False
    assert await bot._click_confirm_order_submit() == "submitted"
    assert bot._confirm_submit_inflight is True
    assert evaluations == 2


@pytest.mark.asyncio
async def test_receipt_gate_waits_once_then_continues_after_user_configuration(monkeypatch):
    bot = _make_bot()
    submit_results = iter(("receipt-required", "receipt-required", "submitted"))
    reports: list[str] = []
    sleeps: list[float] = []

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {"state": "confirm_order", "url": CONFIRM_ORDER_URL}

    async def fake_submit_confirm_order():
        return next(submit_results)

    async def fake_wait_for_payment_gateway():
        return True

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_confirm_order_submit", fake_submit_confirm_order)
    monkeypatch.setattr(bot, "_wait_for_payment_gateway", fake_wait_for_payment_gateway)
    monkeypatch.setattr(bot, "_report", reports.append)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._run_state_machine() is True
    assert sleeps.count(flow_module.RECEIPT_GATE_RETRY_SECONDS) == 2
    assert sum("valid receipt setting" in message for message in reports) == 1


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (EXTERNAL_PAYMENT_URL, True),
        ("https://payments.example.test/", True),
        ("http://secure-gateway.example.test/payment/session-123", False),
        (CONFIRM_ORDER_URL, False),
        (CONCESSIONS_URL, False),
        ("https://www.showtimes.com.tw/ticketing/payment", False),
        ("https://payments.showtimes.com.tw/session-123", False),
        ("https://showtimes.com.tw.example.test/phishing", False),
        ("javascript:location.href='https://payments.example.test'", False),
        ("", False),
    ],
)
def test_only_external_https_url_is_a_payment_success(url: str, expected: bool):
    assert flow_module._is_external_https_payment_url(url) is expected


@pytest.mark.asyncio
async def test_wait_for_payment_gateway_stops_on_external_https_without_dom_actions(monkeypatch):
    bot = _make_bot()
    bot._confirm_submit_inflight = True
    urls = iter((CONFIRM_ORDER_URL, EXTERNAL_PAYMENT_URL))
    observed: list[str] = []

    async def fake_get_current_url():
        url = next(urls)
        observed.append(url)
        return url

    async def fake_sleep(_seconds: float):
        return None

    async def fail_dom_operation(*_args, **_kwargs):
        raise AssertionError("payment handoff may read only the current URL")

    monkeypatch.setattr(bot, "_current_url_from_navigation_history", fake_get_current_url)
    monkeypatch.setattr(bot.cdp, "evaluate", fail_dom_operation)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._wait_for_payment_gateway() is True
    assert observed == [CONFIRM_ORDER_URL, EXTERNAL_PAYMENT_URL]


@pytest.mark.asyncio
async def test_wait_for_payment_gateway_rejects_checkout_bounce_without_dom_actions(monkeypatch):
    bot = _make_bot()
    bot._confirm_submit_inflight = True

    async def fake_get_current_url():
        return CONCESSIONS_URL

    async def fail_dom_operation(*_args, **_kwargs):
        raise AssertionError("a checkout bounce must not trigger any DOM or navigation action")

    monkeypatch.setattr(bot, "_current_url_from_navigation_history", fake_get_current_url)
    monkeypatch.setattr(bot.cdp, "evaluate", fail_dom_operation)

    assert await bot._wait_for_payment_gateway() is False


@pytest.mark.asyncio
async def test_wait_for_payment_gateway_timeout_fails_without_resubmitting(monkeypatch):
    bot = _make_bot()
    bot._confirm_submit_inflight = True
    reads = 0

    async def fake_get_current_url():
        nonlocal reads
        reads += 1
        return CONFIRM_ORDER_URL

    async def fake_sleep(_seconds: float):
        return None

    async def fail_dom_operation(*_args, **_kwargs):
        raise AssertionError("a payment timeout must remain URL-only")

    monkeypatch.setattr(flow_module, "CONFIRM_SUBMIT_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(bot, "_current_url_from_navigation_history", fake_get_current_url)
    monkeypatch.setattr(bot.cdp, "evaluate", fail_dom_operation)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await bot._wait_for_payment_gateway() is False
    assert reads <= 1


@pytest.mark.asyncio
async def test_confirm_submit_is_one_shot_when_payment_handoff_fails(monkeypatch):
    bot = _make_bot()
    submit_calls = 0

    async def fake_wait_page_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_read_state():
        return {"state": "confirm_order", "url": CONFIRM_ORDER_URL}

    async def fake_submit_confirm_order():
        nonlocal submit_calls
        submit_calls += 1
        return "submitted"

    async def fake_wait_for_payment_gateway():
        return False

    async def fail_generic_action(*_args, **_kwargs):
        raise AssertionError("no generic action is allowed after order submission")

    monkeypatch.setattr(bot, "_wait_page_ready", fake_wait_page_ready)
    monkeypatch.setattr(bot, "_read_state", fake_read_state)
    monkeypatch.setattr(bot, "_click_confirm_order_submit", fake_submit_confirm_order)
    monkeypatch.setattr(bot, "_wait_for_payment_gateway", fake_wait_for_payment_gateway)
    monkeypatch.setattr(bot, "_click_popup_confirm", fail_generic_action)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", fail_generic_action)
    monkeypatch.setattr(bot, "_click_next_button", fail_generic_action)
    monkeypatch.setattr(bot, "_reload_stale_event_page", fail_generic_action)
    monkeypatch.setattr(bot, "_reload_stale_seat_page", fail_generic_action)
    monkeypatch.setattr(bot, "_navigate_to_saved_event_page", fail_generic_action)

    assert await bot._run_state_machine() is False
    assert submit_calls == 1


@pytest.mark.asyncio
async def test_cdp_error_after_confirm_submit_never_reloads_or_reconnects(monkeypatch):
    bot = _make_bot()
    bot._confirm_submit_inflight = True
    connect_calls = 0
    state_machine_calls = 0
    sent_methods: list[str] = []

    class Target:
        url = CONFIRM_ORDER_URL
        title = "ShowTimes"

    async def fake_connect(*, cdp_url: str, page_url_substring: str):  # noqa: ARG001
        nonlocal connect_calls
        connect_calls += 1
        return Target()

    async def fake_send(method: str, params: dict | None = None):  # noqa: ARG001
        sent_methods.append(method)
        if method == "Page.reload":
            raise AssertionError("a possible payment page must never be reloaded")
        return {}

    async def fake_run_state_machine():
        nonlocal state_machine_calls
        state_machine_calls += 1
        raise CDPError("connection changed after the order was submitted")

    async def fail_reconnect_cleanup():
        raise AssertionError("a submitted order must not enter reconnect recovery")

    monkeypatch.setattr(bot.cdp, "connect", fake_connect)
    monkeypatch.setattr(bot.cdp, "_send", fake_send)
    monkeypatch.setattr(bot.cdp, "close", fail_reconnect_cleanup)
    monkeypatch.setattr(bot, "_run_state_machine", fake_run_state_machine)

    assert await bot.run() is False
    assert connect_calls == 1
    assert state_machine_calls == 1
    assert sent_methods == ["Page.enable"]
