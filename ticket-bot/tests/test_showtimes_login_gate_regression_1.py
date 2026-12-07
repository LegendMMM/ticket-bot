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

    async def fake_stable_confirmation():
        return True

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)

    monkeypatch.setattr(flow, "_wait_page_ready", fake_ready)
    monkeypatch.setattr(flow, "_read_state", fake_state)
    monkeypatch.setattr(flow.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(flow, "_set_ticket_quantity", fake_ticket_quantity)
    monkeypatch.setattr(flow, "_wait_for_stable_confirm_order", fake_stable_confirmation)
    monkeypatch.setattr(flow, "_report", reports.append)
    monkeypatch.setattr("ticket_bot.showtimes_takeover.flow.asyncio.sleep", fake_sleep)

    assert await flow._run_state_machine() is True
    assert evaluations.count(flow_module.READ_AUTH_GATE_JS) == 2
    assert sleeps.count(1.0) == 2
    assert sum("login required" in message.lower() for message in reports) == 1


def _page_state(pathname: str, password_visible: bool):
    import json
    import shutil
    import subprocess

    from ticket_bot.showtimes_takeover import flow

    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for isolated DOM regression")
    script = """
const vm=require('node:vm');const input=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const box={getBoundingClientRect:()=>({width:input.visible?120:0,height:input.visible?30:0})};
const ctx={location:{href:'https://www.showtimes.com.tw'+input.path,pathname:input.path},
  document:{readyState:'complete',body:{innerText:''},querySelectorAll:()=>input.password?[box]:[]},
  window:{getComputedStyle:()=>({display:'block',visibility:'visible'})}};
process.stdout.write(JSON.stringify(vm.runInNewContext(input.js,ctx)));
"""
    done = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, encoding="utf-8", check=True,
        input=json.dumps({"js": flow.READ_PAGE_STATE_JS, "path": pathname,
                          "password": True, "visible": password_visible}))
    return json.loads(done.stdout)


@pytest.mark.parametrize("pathname,password_visible,expected", [
    ("/ticketing/cart/selectSeats", True, True),          # login modal over the seat page
    ("/ticketing/cart/selectSeats", False, False),        # hidden password box is not a wall
    ("/login", False, True),                              # redirected to a login page
    ("/member/login/", False, True),
    ("/ticketing/selectEvents/1/2", False, False),
])
def test_page_state_reports_login_wall_anywhere(pathname, password_visible, expected):
    assert _page_state(pathname, password_visible)["authGate"] is expected


@pytest.mark.asyncio
async def test_login_wall_alerts_discord_once_and_resumes(monkeypatch):
    from ticket_bot.showtimes_takeover import flow

    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(
        name="ShowTimes login wall", platform="showtimes", url="", ticket_count=1))
    warnings, reports = [], []
    bot._warning_callback = warnings.append
    bot._status_callback = reports.append

    async def no_wait(_seconds):
        pass
    monkeypatch.setattr(flow.asyncio, "sleep", no_wait)

    assert await bot._handle_auth_gate({"authGate": False}, "select_seats") is False
    assert not warnings
    for _ in range(5):                                   # stays on the wall: one alert only
        assert await bot._handle_auth_gate({"authGate": True}, "select_seats") is True
    assert len(warnings) == 1 and "登入頁" in warnings[0] and "選位頁" in warnings[0]
    assert not bot._stop_requested

    assert await bot._handle_auth_gate({"authGate": False}, "select_seats") is False
    assert any("登入已完成" in message for message in reports)
    # Hitting it again right away is logged but not re-sent to Discord.
    assert await bot._handle_auth_gate({"authGate": True}, "select_ticket_types") is True
    assert len(warnings) == 1
    bot._auth_gate_active = False
    bot._auth_gate_alerted_at -= flow._AUTH_GATE_ALERT_INTERVAL_SECONDS + 1
    assert await bot._handle_auth_gate({"authGate": True}, "unknown") is True
    assert len(warnings) == 2 and "訂票流程外" in warnings[1]
