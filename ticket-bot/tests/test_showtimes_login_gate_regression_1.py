from __future__ import annotations

import pytest

from ticket_bot.config import AppConfig, EventConfig
import ticket_bot.showtimes_takeover.flow as flow_module
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow


# Regression: ISSUE-001 — login modal caused a tight no-ticket-row retry loop
# Found by /qa on 2026-08-25
# Report: .gstack/qa-reports/qa-report-showtimes-local-2026-08-25.md
@pytest.mark.asyncio
async def test_login_gate_waits_without_scanning_ticket_rows(monkeypatch):
    cfg = AppConfig()
    event = EventConfig(
        name="ShowTimes login gate",
        platform="showtimes",
        url="https://www.showtimes.com.tw/ticketing",
        ticket_count=2,
    )
    flow = ShowtimesTakeoverFlow(cfg, event)
    reports: list[str] = []
    evaluations: list[str] = []
    sleeps: list[float] = []
    auth_responses = iter(({"active": True}, {"active": True}, {"active": False}))
    states = iter(
        (
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/1",
            },
            {
                "state": "select_ticket_types",
                "url": "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/1",
            },
            {
                "state": "confirm_order",
                "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
            },
        )
    )

    async def fake_ready(timeout: float = 1.5):  # noqa: ARG001
        return None

    async def fake_state():
        return next(states)

    async def fake_evaluate(expression: str):
        evaluations.append(expression)
        if expression == flow_module.READ_AUTH_GATE_JS:
            return next(auth_responses)
        return None

    async def fake_ticket_quantity():
        return False

    async def fake_submit_confirm_order():
        return "submitted"

    async def fake_wait_for_payment_gateway():
        return True

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)

    monkeypatch.setattr(flow, "_wait_page_ready", fake_ready)
    monkeypatch.setattr(flow, "_read_state", fake_state)
    monkeypatch.setattr(flow.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(flow, "_set_ticket_quantity", fake_ticket_quantity)
    monkeypatch.setattr(flow, "_click_confirm_order_submit", fake_submit_confirm_order)
    monkeypatch.setattr(flow, "_wait_for_payment_gateway", fake_wait_for_payment_gateway)
    monkeypatch.setattr(flow, "_report", reports.append)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await flow._run_state_machine() is True
    assert evaluations.count(flow_module.READ_AUTH_GATE_JS) == 2
    assert sleeps.count(1.0) == 2
    assert sum("login required" in message.lower() for message in reports) == 1
