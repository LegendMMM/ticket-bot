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
async def test_login_wall_alerts_only_when_auto_login_cannot_continue(monkeypatch):
    from ticket_bot.showtimes_takeover import flow

    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(
        name="ShowTimes login wall", platform="showtimes", url="", ticket_count=1))
    warnings, reports = [], []
    bot._warning_callback = warnings.append
    bot._status_callback = reports.append
    wall = {"authGate": True}

    async def no_wait(_seconds):
        pass

    async def password_empty(_expression):
        return {"found": False, "reason": "password-empty"}
    monkeypatch.setattr(flow.asyncio, "sleep", no_wait)
    monkeypatch.setattr(bot.cdp, "evaluate", password_empty)

    assert await bot._handle_auth_gate({"authGate": False}, "select_seats") is False
    assert await bot._handle_auth_gate(wall, "select_seats") is True
    assert not warnings and any("撞到秀泰登入頁" in message for message in reports)
    for _ in range(5):                                   # cannot press: one alert only
        bot._auth_login_next_at = 0.0
        assert await bot._handle_auth_gate(wall, "select_seats") is True
    assert len(warnings) == 1 and "選位頁" in warnings[0] and "密碼沒有自動填入" in warnings[0]
    assert not bot._stop_requested

    assert await bot._handle_auth_gate({"authGate": False}, "select_seats") is False
    assert any("登入已完成" in message for message in reports)
    # A new wall right away is held back, then sent once the interval has passed.
    await bot._handle_auth_gate(wall, "unknown")
    bot._auth_login_next_at = 0.0
    await bot._handle_auth_gate(wall, "unknown")
    assert len(warnings) == 1
    bot._auth_gate_alerted_at -= flow._AUTH_GATE_ALERT_INTERVAL_SECONDS + 1
    await bot._handle_auth_gate(wall, "unknown")
    assert len(warnings) == 2 and "訂票流程外" in warnings[1]


def _login_submit(password_value: str, autofilled: bool, button_text: str, disabled: bool = False,
                  captcha: str | None = None):
    import json
    import shutil
    import subprocess

    from ticket_bot.showtimes_takeover import flow

    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for isolated DOM regression")
    script = """
const vm=require('node:vm');const input=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const rect=()=>({left:100,top:200,width:80,height:40});
const button={innerText:input.text,disabled:input.disabled,getBoundingClientRect:rect,
  getAttribute:()=>null,scrollIntoView:()=>{}};
const other={innerText:'忘記密碼？',getBoundingClientRect:rect,getAttribute:()=>null,scrollIntoView:()=>{}};
const scope={querySelectorAll:()=>[other,button]};
const box={value:input.value,matches:()=>input.autofilled,getBoundingClientRect:rect,closest:()=>scope};
const ctx={document:{querySelectorAll:()=>[box],body:scope,
  querySelector:()=>input.captcha===null?null:{value:input.captcha}},
  window:{getComputedStyle:()=>({display:'block',visibility:'visible'})}};
process.stdout.write(JSON.stringify(vm.runInNewContext(input.js,ctx)));
"""
    done = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, encoding="utf-8", check=True,
        input=json.dumps({"js": flow.READ_LOGIN_SUBMIT_JS, "value": password_value,
                          "autofilled": autofilled, "text": button_text, "disabled": disabled,
                          "captcha": captcha}))
    return json.loads(done.stdout)


def test_login_submit_needs_a_filled_password_and_an_enabled_login_button():
    assert _login_submit("secret", False, "登入會員") == {"found": True, "label": "登入會員", "x": 140, "y": 220}
    assert _login_submit("", True, " 登入 ")["found"] is True          # Chrome autofill hides the value
    assert _login_submit("", False, "登入會員")["reason"] == "password-empty"
    assert _login_submit("secret", False, "註冊")["reason"] == "no-login-button"
    assert _login_submit("secret", False, "登入會員", disabled=True)["reason"] == "login-button-disabled"
    assert _login_submit("secret", False, "登入會員", captcha="")["reason"] == "captcha-pending"
    assert _login_submit("secret", False, "登入會員", captcha="token")["found"] is True


@pytest.mark.asyncio
async def test_login_wall_presses_login_after_delay_and_gives_up_after_three(monkeypatch):
    from ticket_bot.showtimes_takeover import flow

    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(
        name="ShowTimes auto login", platform="showtimes", url="", ticket_count=1))
    warnings, clicks = [], []
    bot._warning_callback = warnings.append
    bot._status_callback = lambda _message: None
    button = {"found": True, "label": "登入會員", "x": 10, "y": 20}

    async def no_wait(_seconds):
        pass

    async def fake_evaluate(expression):
        assert expression == flow.READ_LOGIN_SUBMIT_JS
        return button

    async def fake_click(x, y):
        clicks.append((x, y))

    monkeypatch.setattr(flow.asyncio, "sleep", no_wait)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot.cdp, "dispatch_click", fake_click)
    gate = {"authGate": True}

    for _ in range(3):                                   # inside the 5 second wait: no click
        assert await bot._handle_auth_gate(gate, "select_ticket_types") is True
    assert not clicks
    bot._auth_login_next_at -= flow._AUTH_LOGIN_DELAY_SECONDS
    assert await bot._handle_auth_gate(gate, "select_ticket_types") is True
    assert clicks == [(10.0, 20.0)]
    assert await bot._handle_auth_gate(gate, "select_ticket_types") is True
    assert len(clicks) == 1                              # waits before the next try
    for _ in range(2):
        bot._auth_login_next_at = 0.0
        await bot._handle_auth_gate(gate, "select_ticket_types")
    await bot._handle_auth_gate(gate, "select_ticket_types")
    assert len(clicks) == flow._AUTH_LOGIN_MAX_ATTEMPTS
    assert not warnings                                  # the last press may still work
    for _ in range(3):
        bot._auth_login_next_at = 0.0
        await bot._handle_auth_gate(gate, "select_ticket_types")
    assert len(clicks) == flow._AUTH_LOGIN_MAX_ATTEMPTS
    assert len(warnings) == 1 and "不再自動按" in warnings[0]

    # Password not filled in: never clicks.
    assert await bot._handle_auth_gate({"authGate": False}, "select_ticket_types") is False
    button = {"found": False, "reason": "password-empty"}
    await bot._handle_auth_gate(gate, "select_ticket_types")
    bot._auth_login_next_at = 0.0
    await bot._handle_auth_gate(gate, "select_ticket_types")
    assert len(clicks) == flow._AUTH_LOGIN_MAX_ATTEMPTS


def _header_status(text: str, icon: str, covered: bool = False, visible: bool = True):
    import json
    import shutil
    import subprocess

    from ticket_bot.showtimes_takeover import flow

    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for isolated DOM regression")
    script = """
const vm=require('node:vm');const input=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const size=input.visible?1:0;
const button={innerText:input.text,contains:(n)=>n===button,
  getBoundingClientRect:()=>({left:800,top:10,width:90*size,height:40*size}),
  querySelector:(q)=>q==='svg.'+input.icon?{}:null};
const ctx={document:{querySelectorAll:()=>[button],elementFromPoint:()=>input.covered?{}:button},
  window:{getComputedStyle:()=>({display:'block',visibility:'visible'})}};
process.stdout.write(JSON.stringify(vm.runInNewContext(input.js,ctx)));
"""
    done = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, encoding="utf-8", check=True,
        input=json.dumps({"js": flow.READ_HEADER_LOGIN_JS, "text": text, "icon": icon,
                          "covered": covered, "visible": visible}))
    return json.loads(done.stdout)


def test_header_login_status():
    assert _header_status("登入", "lucide-log-in") == {"status": "logged_out", "x": 845, "y": 30}
    assert _header_status("登入", "lucide-log-in", covered=True) == {"status": "covered"}
    assert _header_status("王小明", "lucide-user") == {"status": "logged_in"}       # name not returned
    assert _header_status("登入", "lucide-log-in", visible=False) == {"status": "unknown"}


def _prelogin_bot(monkeypatch, seconds_left):
    from datetime import datetime, timedelta

    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(
        name="ShowTimes prelogin", platform="showtimes", url="", ticket_count=1))
    if seconds_left is not None:
        bot._sale_time = datetime.now(flow_module.TAIPEI_TIMEZONE) + timedelta(seconds=seconds_left)
    bot.header = {"status": "logged_out", "x": 5, "y": 6}
    bot.clicks, bot.warnings, bot.reads = [], [], 0
    bot._warning_callback = bot.warnings.append

    async def no_wait(_seconds):
        pass

    async def fake_evaluate(expression):
        if expression == flow_module.READ_HEADER_LOGIN_JS:
            bot.reads += 1
            return bot.header
        return {"state": "select_events", "url": "", "authGate": True}

    async def fake_click(x, y):
        bot.clicks.append((x, y))

    async def check():
        bot._prelogin_next_at = 0.0
        return await bot._prelogin_before_sale()

    monkeypatch.setattr(flow_module.asyncio, "sleep", no_wait)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)
    monkeypatch.setattr(bot.cdp, "dispatch_click", fake_click)
    bot.check = check
    return bot


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds_left", [None, 660, -5])
async def test_prelogin_only_inside_the_last_ten_minutes(monkeypatch, seconds_left):
    bot = _prelogin_bot(monkeypatch, seconds_left)
    for _ in range(3):
        assert await bot.check() is False
    assert bot.reads == 0 and not bot.clicks


@pytest.mark.asyncio
async def test_prelogin_opens_login_box_and_stops_after_three(monkeypatch):
    bot = _prelogin_bot(monkeypatch, 590)
    assert await bot.check() is False                    # first sighting may be a page still loading
    assert await bot.check() is True
    assert bot.clicks == [(5.0, 6.0)]
    for _ in range(10):
        await bot.check()
    assert len(bot.clicks) == flow_module._PRELOGIN_MAX_OPENS
    assert len(bot.warnings) == 1


@pytest.mark.asyncio
async def test_prelogin_leaves_a_logged_in_page_alone(monkeypatch):
    bot = _prelogin_bot(monkeypatch, 300)
    bot.header = {"status": "logged_in"}
    for _ in range(3):
        assert await bot.check() is False
    assert not bot.clicks and not bot.warnings
    assert await bot._prelogin_before_sale() is False
    assert bot.reads == 3                                # not re-read on every refresh loop


@pytest.mark.asyncio
async def test_pending_human_check_waits_then_alerts_without_clicking(monkeypatch):
    bot = _prelogin_bot(monkeypatch, 300)

    async def pending(_expression):
        return {"found": False, "reason": "captcha-pending"}
    monkeypatch.setattr(bot.cdp, "evaluate", pending)
    gate = {"authGate": True}
    await bot._handle_auth_gate(gate, "select_events")
    bot._auth_login_next_at = 0.0
    await bot._handle_auth_gate(gate, "select_events")
    assert not bot.warnings                              # it often passes by itself
    bot._auth_gate_since -= flow_module._AUTH_CAPTCHA_GRACE_SECONDS
    await bot._handle_auth_gate(gate, "select_events")
    assert len(bot.warnings) == 1 and "驗證您是人類" in bot.warnings[0] and not bot.clicks
