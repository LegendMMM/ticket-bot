"""While the ShowTimes site is busy the bot only watches; it acts once the site has answered."""

from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from showtimes_bot import web_app
from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.showtimes_takeover import flow as flow_module
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow

SITE = "https://www.showtimes.com.tw"
TICKETS = {"state": "select_ticket_types", "url": f"{SITE}/ticketing/cart/selectTicketTypes/4877659"}
SEATS = {"state": "select_seats", "url": f"{SITE}/ticketing/cart/selectSeats"}
CART_ROOT = {"state": "unknown", "url": f"{SITE}/ticketing/cart"}
CONFIRM = {"state": "confirm_order", "url": f"{SITE}/ticketing/cart/confirmOrder"}
ORDERING = {"busy": True, "message": "建立訂單中，請稍候…"}
IDLE = {"busy": False}


def _make_bot(monkeypatch) -> tuple[ShowtimesTakeoverFlow, SimpleNamespace]:
    config = AppConfig()
    config.showtimes.seat_selection_mode = "center_auto"
    config.showtimes.takeover.cdp_url = "http://127.0.0.1:9333"
    event = EventConfig(name="t", platform="showtimes", url=f"{SITE}/ticketing", ticket_count=2)
    bot = ShowtimesTakeoverFlow(config, event)
    seen = SimpleNamespace(now=1000.0, sleeps=[], scripts=[], warnings=[], logs=[])
    bot.set_warning_callback(seen.warnings.append)
    bot.set_status_callback(seen.logs.append)

    async def fake_sleep(seconds):
        seen.sleeps.append(seconds)
        seen.now += seconds

    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: seen.now))
    return bot, seen


def _drive(monkeypatch, bot, pages, statuses):
    """Run the state machine over scripted pages; returns the actions it took."""
    actions: list[str] = []
    page_iter, status_iter = iter(pages), iter(statuses)

    async def ready(timeout=1.0):  # noqa: ARG001
        return None

    async def state():
        return next(page_iter)

    async def status():
        return next(status_iter)

    async def nothing():
        return ""

    async def quantity():
        actions.append("quantity")
        return True

    async def click_next(step):
        actions.append(f"next:{step}")
        return True

    async def stable():
        return True

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_read_state", state)
    monkeypatch.setattr(bot, "_read_site_status", status)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", nothing)
    monkeypatch.setattr(bot, "_click_popup_confirm", nothing)
    monkeypatch.setattr(bot, "_set_ticket_quantity", quantity)
    monkeypatch.setattr(bot, "_click_next_button", click_next)
    monkeypatch.setattr(bot, "_restore_wiped_ticket_count", nothing)
    monkeypatch.setattr(bot, "_wait_for_stable_confirm_order", stable)
    return actions


@pytest.mark.asyncio
async def test_running_order_is_never_sent_again_and_the_user_is_told_once(monkeypatch):
    bot, seen = _make_bot(monkeypatch)
    rounds = 700    # 140 s of 「建立訂單中」, far beyond the 30 s re-click setting
    actions = _drive(monkeypatch, bot, [TICKETS] * (rounds + 1) + [CONFIRM], [IDLE] + [ORDERING] * rounds)

    assert await bot._run_state_machine() is True
    assert actions == ["quantity", "next:ticket type"]
    assert len(seen.warnings) == 1
    assert "超過 60 秒" in seen.warnings[0]


@pytest.mark.asyncio
async def test_order_found_running_after_a_reconnect_is_adopted(monkeypatch):
    bot, _ = _make_bot(monkeypatch)
    actions = _drive(monkeypatch, bot, [TICKETS] * 4 + [CONFIRM], [ORDERING, ORDERING, IDLE, IDLE])

    assert await bot._run_state_machine() is True
    assert actions == [], "the order was already on its way"


@pytest.mark.asyncio
async def test_click_without_any_reaction_is_repeated_after_the_quiet_time(monkeypatch):
    bot, _ = _make_bot(monkeypatch)
    bot.timing.ticket_next_retry_seconds = 3.0
    rounds = 17     # 3.4 s of nothing at 0.2 s per look
    actions = _drive(monkeypatch, bot, [TICKETS] * rounds + [CONFIRM], [IDLE] * rounds)

    assert await bot._run_state_machine() is True
    assert actions.count("next:ticket type") == 2


@pytest.mark.asyncio
async def test_failed_connections_are_retried_with_growing_pauses(monkeypatch):
    bot, seen = _make_bot(monkeypatch)
    failed = {"busy": False, "failed": True, "message": "網路連線失敗"}

    async def status():
        return failed

    monkeypatch.setattr(bot, "_read_site_status", status)
    bot._seat_next_inflight = bot._ticket_next_inflight = True
    pauses = []
    for _ in range(5):
        before = seen.now
        assert await bot._wait_for_site("select_seats") is True
        pauses.append(round(seen.now - before, 3))
    assert pauses == [1, 2, 4, 5, 5]
    assert not bot._seat_next_inflight and not bot._ticket_next_inflight
    assert bot._seat_blacklist == set()


@pytest.mark.asyncio
async def test_pages_outside_the_cart_are_not_inspected(monkeypatch):
    bot, _ = _make_bot(monkeypatch)

    async def fail():
        raise AssertionError("must not be read")

    monkeypatch.setattr(bot, "_read_site_status", fail)
    for state in ("select_events", "confirm_order", "unknown"):
        assert await bot._wait_for_site(state) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity, restored", [(0, True), (2, False)])
async def test_wiped_ticket_count_is_put_back_without_sending(monkeypatch, quantity, restored):
    bot, _ = _make_bot(monkeypatch)
    bot._ticket_target_identity = "全票 $320"
    scripts = []

    async def evaluate(expression):
        scripts.append(expression)
        if expression == flow_module.READ_TICKET_ROWS_JS:
            return [{"rowId": 0, "identity": "全票 $320", "quantity": quantity}]
        assert "__TARGET_COUNT__" not in expression
        return {"identity": "全票 $320", "quantity": 2, "changed": True}

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    await bot._restore_wiped_ticket_count()
    assert len(scripts) == (2 if restored else 1)
    assert not any("下一步" in script for script in scripts)


def _seat_snapshot(**overrides):
    seats = [
        {"key": f"座位 4排{n}號", "label": f"座位 4排{n}號", "row": 4, "number": n, "left": n * 36, "top": 100,
         "width": 32, "height": 32, "selected": n < 3, "disabled": False, "available": n >= 3}
        for n in range(1, 7)
    ]
    return {"routeOk": True, "mapReady": True, "selectedCount": 2, "requiredFromPage": 2, "seats": seats, **overrides}


@pytest.mark.asyncio
async def test_seat_lock_that_failed_on_the_connection_keeps_the_same_seats(monkeypatch):
    bot, _ = _make_bot(monkeypatch)
    dialogs = iter([{"dismissed": True, "message": "錯誤 座位保留失敗，請試選取別的座位 網路連線失敗，請稍後再試"}])
    locks = []

    async def evaluate(expression):
        if expression == flow_module.CLICK_SEAT_ERROR_DIALOG_JS:
            return next(dialogs, None)
        if expression == flow_module.READ_SEAT_MAP_JS:
            return _seat_snapshot()
        assert "expectedKeys" in expression, "no seat may be clicked off or on"
        locks.append(expression)
        return {"clicked": True}

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    bot._seat_next_inflight = True
    bot._seat_attempted_keys = {"座位 4排1號", "座位 4排2號"}

    assert await bot._auto_select_seats() is False
    assert bot._seat_blacklist == set()
    assert await bot._auto_select_seats() is True
    assert len(locks) == 1


@pytest.mark.asyncio
async def test_seat_page_without_ticket_count_goes_back_instead_of_burning_seats(monkeypatch):
    bot, seen = _make_bot(monkeypatch)
    bot._ticket_page_path = "/ticketing/cart/selectTicketTypes/4877659"
    moves = []

    async def evaluate(expression):
        if expression == flow_module.CLICK_SEAT_ERROR_DIALOG_JS:
            return None
        if expression == flow_module.READ_SEAT_MAP_JS:
            return _seat_snapshot(selectedCount=1, requiredFromPage=0, ticketCountLost=True)
        moves.append((seen.now, expression))
        return {"scheduled": True}

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    for _ in range(80):
        assert await bot._auto_select_seats() is False
        seen.now += 0.1
    assert bot._seat_blacklist == set()
    assert [round(at - 1000, 1) for at, _ in moves] == [1.0, 6.0]
    assert "back = true" in moves[0][1], "first without a full page load"
    assert "back = false" in moves[1][1]
    assert all("/ticketing/cart/selectTicketTypes/4877659" in script for _, script in moves)


@pytest.mark.asyncio
async def test_empty_cart_page_reopens_the_seat_page(monkeypatch):
    bot, _ = _make_bot(monkeypatch)
    actions = _drive(monkeypatch, bot, [SEATS, CART_ROOT, CONFIRM], [IDLE] * 3)
    scripts = []

    async def evaluate(expression):
        scripts.append(expression)
        return {"scheduled": True}

    async def seats():
        actions.append("seats")
        return False

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    monkeypatch.setattr(bot, "_auto_select_seats", seats)
    assert await bot._run_state_machine() is True
    assert actions == ["seats"], "the order must not be sent again"
    assert len(scripts) == 1 and '"/ticketing/cart/selectSeats"' in scripts[0]


def test_only_real_cart_paths_are_accepted():
    assert flow_module._is_cart_root_url(f"{SITE}/ticketing/cart/")
    assert not flow_module._is_cart_root_url(SEATS["url"])
    assert flow_module._ticket_page_path(TICKETS["url"]) == "/ticketing/cart/selectTicketTypes/4877659"
    assert flow_module._ticket_page_path(SEATS["url"]) == ""


FAKE_PAGE = r"""
const [script, path, layer, dialogs] = JSON.parse(require("fs").readFileSync(0, "utf8"));
const clicks = [];
const node = (text, extra = {}) => ({
  textContent: text, innerText: text, disabled: false,
  getBoundingClientRect: () => ({width: 100, height: 40}),
  querySelector: () => null, querySelectorAll: () => [], closest: () => null, getAttribute: () => null, ...extra,
});
const wait = node(layer.text, {
  classList: {contains: (name) => layer.classes.includes(name)}, querySelector: () => ({}),
});
const boxes = dialogs.map((d) => node(d.text, {
  getAttribute: (name) => (name === "data-state" ? d.state : null),
  querySelectorAll: (selector) => (selector === "button" ? [node("關閉", {click: () => clicks.push(d.text)})] : []),
}));
globalThis.location = {pathname: path};
globalThis.getComputedStyle = () => ({display: "block", visibility: "visible"});
globalThis.document = {querySelectorAll: (selector) => (selector === ".fixed" ? [wait] : boxes)};
console.log(JSON.stringify({value: eval(script), clicks}));
"""
OFF = {"text": "", "classes": ["fixed", "pointer-events-none", "opacity-0"]}


@pytest.mark.parametrize("path, layer, dialogs, value, clicks", [
    ("selectTicketTypes/1", {"text": "建立訂單中，請稍候…", "classes": ["fixed", "opacity-100"]}, [],
     {"busy": True, "message": "建立訂單中，請稍候…"}, 0),
    ("selectSeats", OFF, [], {"busy": False}, 0),
    ("selectSeats", OFF, [{"text": "座位保留失敗 網路連線失敗，請稍後再試", "state": "open"}],
     {"busy": False, "failed": True, "message": "網路連線失敗"}, 1),
    # Fading out: already handled, must not count as another failure.
    ("selectSeats", OFF, [{"text": "座位保留失敗 網路連線失敗，請稍後再試", "state": "closed"}], {"busy": False}, 0),
    # The site judged the seats: left to the seat logic, which picks others.
    ("selectSeats", OFF, [{"text": "座位保留失敗 所選座位已被選走，請重新選位", "state": "open"}], {"busy": False}, 0),
    ("confirmOrder", OFF, [{"text": "網路連線失敗，請稍後再試", "state": "open"}], None, 0),
])
def test_site_status_script(path, layer, dialogs, value, clicks):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to run the page script")
    payload = json.dumps([flow_module.READ_SITE_STATUS_JS, f"/ticketing/cart/{path}", layer, dialogs])
    done = subprocess.run([node, "-e", FAKE_PAGE], input=payload, capture_output=True, text=True, encoding="utf-8",
                          timeout=20, check=True)
    result = json.loads(done.stdout)
    assert result["value"] == value
    assert len(result["clicks"]) == clicks


def test_task_chrome_keeps_covered_windows_running(monkeypatch, tmp_path):
    commands = []
    opened = iter([False, True])
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: next(opened))
    monkeypatch.setattr(web_app, "_detect_chrome_executable", lambda: "/usr/bin/chrome")
    monkeypatch.setattr(web_app, "_debug_user_data_dir", lambda *_args: tmp_path / "profile")
    monkeypatch.setattr(web_app.subprocess, "Popen", lambda command, **_kwargs: commands.append(command))
    assert web_app._launch_handoff_browser(9400)[0] is True
    assert set(web_app.KEEP_ACTIVE_CHROME_ARGS) <= set(commands[0])
    assert commands[0][-1] == web_app.DEFAULT_URL
