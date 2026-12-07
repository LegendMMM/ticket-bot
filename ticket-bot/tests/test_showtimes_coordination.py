from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import shutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.showtimes_takeover.coordination import SeatCoordinator
import ticket_bot.showtimes_takeover.flow as flow_module
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow


def _make_bot(coordinator, owner="job-a:run-1", mode="center_auto", event_id="123"):
    config = AppConfig()
    config.showtimes.seat_selection_mode = mode
    config.showtimes.seat_anchor = "4-3"
    config.showtimes.takeover.cdp_url = "http://127.0.0.1:9333"
    event = EventConfig(
        name=owner, platform="showtimes", ticket_count=2,
        url="https://www.showtimes.com.tw/ticketing",
    )
    bot = ShowtimesTakeoverFlow(config, event)
    bot.set_seat_coordinator(coordinator, owner)
    if event_id is not None:
        assert bot._observe_coordinated_event(
            f"https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/{event_id}"
        )
    return bot


def _seats():
    return [
        {
            "key": f"座位 {row}排{number}號",
            "label": f"座位 {row}排{number}號",
            "row": row,
            "number": number,
            "left": (number - 1) * 36,
            "top": row * 40,
            "width": 32,
            "height": 32,
            "selected": False,
            "available": True,
        }
        for row in (3, 4, 5)
        for number in range(1, 7)
    ]


class _SeatPage:
    """Each worker sees its own stale seat map, never another worker's clicks."""

    def __init__(self):
        self.seats = _seats()
        self.clicks = []
        self.next_count = 0
        self.lock_failed = False
        self.closed = False

    @property
    def selected(self):
        return {seat["key"] for seat in self.seats if seat["selected"]}

    async def evaluate(self, expression):
        await asyncio.sleep(0)
        if expression == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True,
                "mapReady": True,
                "selectedCount": len(self.selected),
                "requiredFromPage": 2,
                "seats": deepcopy(self.seats),
            }
        if expression == flow_module.CLICK_SEAT_ERROR_DIALOG_JS:
            dismissed = self.lock_failed
            self.lock_failed = False
            return {"dismissed": dismissed}
        if expression == flow_module._click_seat_next_js(2, sorted(self.selected)):
            assert len(self.selected) == 2
            self.next_count += 1
            return {"clicked": True, "selectedCount": 2, "target": 2}
        for seat in self.seats:
            if expression == flow_module._click_one_seat_js(seat["key"]):
                before = len(self.selected)
                seat["selected"] = not seat["selected"]
                seat["available"] = not seat["selected"]
                self.clicks.append(seat["key"])
                return {"clicked": True, "before": before, "after": len(self.selected)}
        raise AssertionError("Unexpected CDP expression in coordinated seat test")

    async def close(self):
        self.closed = True


def test_group_claim_is_atomic_across_threads():
    coordinator = SeatCoordinator()
    barrier = threading.Barrier(8)

    def reserve(index):
        barrier.wait(timeout=5)
        return index, coordinator.claim("showtimes:123", f"job-{index}:run", ["4-3", "4-4"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(8)))
    winners = [index for index, claimed in results if claimed]
    assert len(winners) == 1
    winner = f"job-{winners[0]}:run"
    assert coordinator.blocked("showtimes:123", winner) == set()
    assert coordinator.blocked("showtimes:123", "observer") == {"4-3", "4-4"}


def test_failed_group_claim_preserves_previous_group_without_partial_claims():
    coordinator = SeatCoordinator()
    assert coordinator.claim("event", "a", ["old"])
    assert coordinator.claim("event", "b", ["taken"])
    assert not coordinator.claim("event", "a", ["free", "taken"])
    assert coordinator.blocked("event", "b") == {"old"}
    assert coordinator.blocked("event", "a") == {"taken"}
    assert coordinator.claim("event", "c", ["free"])


def test_same_scene_requires_distinct_seats_but_other_scenes_are_independent():
    coordinator = SeatCoordinator()
    assert coordinator.claim("showtimes:123", "a", ["4-3"])
    assert not coordinator.claim("showtimes:123", "b", ["4-3"])
    assert coordinator.claim("showtimes:123", "b", ["4-4"])
    assert coordinator.claim("showtimes:456", "b", ["4-3"])
    assert coordinator.blocked("showtimes:123", "a") == {"4-4"}
    assert coordinator.blocked("showtimes:456", "a") == {"4-3"}


def test_replacement_and_release_are_scoped_to_owner_and_event():
    coordinator = SeatCoordinator()
    assert coordinator.claim("first", "a", ["1", "2"])
    assert coordinator.claim("second", "a", ["1"])
    assert coordinator.claim("first", "b", ["3"])
    assert coordinator.claim("first", "a", ["2", "4"])
    assert coordinator.blocked("first", "b") == {"2", "4"}
    coordinator.release("a", "first")
    assert coordinator.blocked("first", "observer") == {"3"}
    assert coordinator.blocked("second", "observer") == {"1"}
    coordinator.release("a")
    assert coordinator.blocked("second", "observer") == set()


def test_release_job_does_not_match_another_job_with_a_shared_prefix():
    coordinator = SeatCoordinator()
    assert coordinator.claim("first", "job:run-1", ["a"])
    assert coordinator.claim("second", "job:run-2", ["b"])
    assert coordinator.claim("first", "job-long:run-1", ["c"])
    assert coordinator.count_for_job("job") == 2
    coordinator.release_job("job")
    assert coordinator.count_for_job("job") == 0
    assert coordinator.count_for_job("job-long") == 1
    assert coordinator.blocked("first", "observer") == {"c"}


def test_begin_run_clears_only_previous_runs_of_same_job():
    coordinator = SeatCoordinator()
    assert coordinator.claim("first", "job:old", ["4-3", "4-4"])
    assert coordinator.claim("second", "job:older", ["4-5"])
    assert coordinator.claim("first", "job-long:run", ["4-6"])
    assert coordinator.begin_run("job:new") == 3
    assert coordinator.count_for_job("job") == 0
    assert coordinator.count_for_job("job-long") == 1
    assert coordinator.claim("first", "job:new", ["4-3", "4-4"])
    assert coordinator.clear_job("job") == {
        "cleared_count": 0, "retained_count": 2, "reservation_count": 2,
    }


def test_manual_clear_during_run_removes_stale_but_retains_active_claims():
    coordinator = SeatCoordinator()
    coordinator.begin_run("job:active")
    assert coordinator.claim("event", "job:active", ["4-3", "4-4"])
    assert coordinator.claim("event", "job:stale", ["4-5"])
    assert coordinator.claim("event", "other:active", ["4-6"])
    assert coordinator.clear_job("job") == {
        "cleared_count": 1, "retained_count": 2, "reservation_count": 2,
    }
    assert coordinator.blocked("event", "observer") == {"4-3", "4-4", "4-6"}
    assert coordinator.count_for_job("other") == 1


def test_end_run_retains_claims_until_safe_manual_clear():
    coordinator = SeatCoordinator()
    coordinator.begin_run("job:run")
    assert coordinator.claim("event", "job:run", ["4-3", "4-4"])
    coordinator.end_run("job:run")
    assert coordinator.count_for_job("job") == 2
    assert coordinator.clear_job("job") == {
        "cleared_count": 2, "retained_count": 0, "reservation_count": 0,
    }
    assert coordinator.clear_job("job") == {
        "cleared_count": 0, "retained_count": 0, "reservation_count": 0,
    }


def test_second_active_run_of_same_job_is_rejected_without_erasing_live_claims():
    coordinator = SeatCoordinator()
    coordinator.begin_run("job:first")
    assert coordinator.claim("event", "job:first", ["4-3", "4-4"])
    with pytest.raises(ValueError, match="already has an active"):
        coordinator.begin_run("job:second")
    assert coordinator.blocked("event", "observer") == {"4-3", "4-4"}
    coordinator.end_run("job:first")
    assert coordinator.begin_run("job:second") == 2
    assert coordinator.count_for_job("job") == 0


def test_begin_run_and_manual_clear_race_never_clear_new_active_claims():
    coordinator = SeatCoordinator()
    assert coordinator.claim("event", "job:old", ["old"])
    barrier = threading.Barrier(2)

    def begin_and_claim():
        barrier.wait(timeout=5)
        coordinator.begin_run("job:new")
        assert coordinator.claim("event", "job:new", ["new"])

    def clear():
        barrier.wait(timeout=5)
        coordinator.clear_job("job")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(begin_and_claim), pool.submit(clear)]
        for future in futures:
            future.result(timeout=5)
    assert coordinator.blocked("event", "observer") == {"new"}


@pytest.mark.parametrize("event,owner", [("", "owner"), ("event", "")])
def test_claim_rejects_missing_identity_without_modifying_reservations(event, owner):
    coordinator = SeatCoordinator()
    assert not coordinator.claim(event, owner, ["4-3"])
    assert coordinator.blocked(event, "observer") == set()


@pytest.mark.parametrize("host", ["showtimes.com.tw", "www.showtimes.com.tw"])
def test_scene_identity_comes_from_actual_ticket_type_route(host):
    bot = _make_bot(SeatCoordinator(), event_id=None)
    assert bot._observe_coordinated_event(
        f"https://{host}/ticketing/cart/selectTicketTypes/4759500/?from=events"
    )
    assert bot._coordinated_event_key == "showtimes:4759500"


@pytest.mark.parametrize("url", [
    "https://www.showtimes.com.tw/ticketing/selectEvents/91/4759500",
    "https://www.showtimes.com.tw/ticketing/cart/selectSeats",
    "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/not-a-number",
    "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123/extra",
    "https://other.example/ticketing/cart/selectTicketTypes/123",
])
def test_similar_routes_cannot_establish_scene_identity(url):
    bot = _make_bot(SeatCoordinator(), event_id=None)
    assert bot._observe_coordinated_event(url)
    assert bot._coordinated_event_key == ""


def test_scene_switch_stops_only_this_flow_and_warns():
    coordinator = SeatCoordinator()
    first = _make_bot(coordinator, "first:run")
    second = _make_bot(coordinator, "second:run")
    warnings = []
    first.set_warning_callback(warnings.append)
    assert not first._observe_coordinated_event(
        "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/456"
    )
    assert first._stop_requested
    assert first._coordinated_event_key == "showtimes:123"
    assert not second._stop_requested
    assert len(warnings) == 1


@pytest.mark.parametrize("path", [
    "/ticketing", "/ticketing/", "/ticketing/selectEvents/91/13018",
    "/ticketing/cart/selectTicketTypes/123", "/ticketing/cart/selectTicketTypes/123/",
])
def test_return_to_ticket_or_event_page_releases_only_own_abandoned_seats(path):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    assert bot._claim_seat_plan([], ["4-3", "4-4"])
    assert coordinator.claim("showtimes:123", "other:run", ["4-5"])
    assert bot._observe_coordinated_event("https://www.showtimes.com.tw" + path)
    assert coordinator.count_for_job("job-a") == 0
    assert coordinator.blocked("showtimes:123", "observer") == {"4-5"}


@pytest.mark.parametrize("url", [
    "https://www.showtimes.com.tw/ticketing/cart/selectSeats",
    "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
    "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
    "https://www.showtimes.com.tw/ticketing/unknown",
    "https://other.example/ticketing",
    "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/not-a-number",
])
def test_unfinished_or_unknown_route_preserves_own_seat_claims(url):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    assert bot._claim_seat_plan([], ["4-3", "4-4"])
    assert bot._observe_coordinated_event(url)
    assert coordinator.count_for_job("job-a") == 2


@pytest.mark.asyncio
async def test_verified_empty_selection_releases_own_claims():
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    page = _SeatPage()
    bot.cdp = page
    for seat in page.seats[:2]:
        seat.update(selected=True, available=False)
    assert bot._claim_seat_plan(page.seats, [])
    assert coordinator.claim("showtimes:123", "other:run", ["other"])
    await bot._clear_selected_seats()
    assert not page.selected
    assert coordinator.count_for_job("job-a") == 0
    assert coordinator.count_for_job("other") == 1


@pytest.mark.asyncio
async def test_failed_or_incomplete_selection_clear_retains_claims(monkeypatch):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    assert bot._claim_seat_plan([], ["4-3", "4-4"])
    seat = dict(_seats()[0], selected=True, available=False)

    async def evaluate(expression):
        if expression == flow_module.READ_SEAT_MAP_JS:
            return {"routeOk": True, "selectedCount": 1, "seats": [seat]}
        return {"clicked": False}

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    await bot._clear_selected_seats(max_clicks=1)
    assert coordinator.count_for_job("job-a") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [
    {"routeOk": False, "selectedCount": 0, "seats": []},
    {"routeOk": True, "mapReady": False, "selectedCount": 0, "seats": []},
    {"routeOk": True, "loading": True, "selectedCount": 0, "seats": []},
    {"routeOk": True, "mapReady": True, "selectedCount": 2, "seats": []},
])
async def test_unready_or_inconsistent_empty_map_does_not_clear_claims(monkeypatch, snapshot):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    assert bot._claim_seat_plan([], ["4-3", "4-4"])
    monkeypatch.setattr(bot.cdp, "evaluate", AsyncMock(return_value=snapshot))
    await bot._clear_selected_seats(max_clicks=1)
    assert coordinator.count_for_job("job-a") == 2


@pytest.mark.asyncio
async def test_unknown_scene_stops_before_any_seat_click():
    bot = _make_bot(SeatCoordinator(), event_id=None)
    page = _SeatPage()
    bot.cdp = page
    warnings = []
    bot.set_warning_callback(warnings.append)
    assert not await bot._auto_select_seats()
    assert bot._stop_requested
    assert page.clicks == []
    assert page.next_count == 0
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_manual_mismatching_map_and_status_never_send_unclaimed_selection(monkeypatch):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator, mode="manual")
    seats = _seats()[:2]
    seats[0].update(selected=True, available=False)
    assert coordinator.claim("showtimes:123", "other:run", [seats[1]["key"]])
    states = iter(["selectSeats", "selectConcessions"])

    async def read_state():
        page = next(states)
        return {"url": f"https://www.showtimes.com.tw/ticketing/cart/{page}"}

    async def empty():
        return ""

    async def evaluate(expression):
        if expression == flow_module.READ_SEAT_MAP_JS:
            return {
                "routeOk": True, "selectedCount": 1, "requiredFromPage": 2,
                "seats": deepcopy(seats),
            }
        if expression == flow_module.READ_SEAT_STATUS_JS:
            # The user selected another seat after the map snapshot was taken.
            return {"selectedCount": 2, "requiredFromPage": 2}
        raise AssertionError("A stale one-seat map must not send a two-seat checkout")

    async def forbidden(*_args):
        raise AssertionError("Unclaimed manual selection must never advance")

    monkeypatch.setattr(bot, "_read_state", read_state)
    monkeypatch.setattr(bot, "_handle_no_seat_if_present", empty)
    monkeypatch.setattr(bot, "_click_popup_confirm", empty)
    monkeypatch.setattr(bot, "_click_next_button", forbidden)
    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    await bot._wait_manual_seat_selection()


@pytest.mark.parametrize("same_keys", [True, False])
def test_coordinated_next_checks_exact_keys_even_if_count_is_unchanged(same_keys):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the isolated DOM fixture")
    expected = ["座位 4排3號", "座位 4排4號"]
    actual = expected if same_keys else ["座位 4排3號", "座位 4排5號"]
    expression = flow_module._click_seat_next_js(2, expected)
    fixture = """
let clicks = 0;
const actual = ACTUAL;
const seats = actual.map(label => ({
    getAttribute(name) {
        return name === 'aria-pressed' ? 'true' : name === 'aria-label' ? label : null;
    }
}));
const next = {innerText: '下一步', disabled: false,
    getAttribute() {return null;}, click() {clicks += 1;}};
const location = {pathname: '/ticketing/cart/selectSeats'};
const document = {querySelectorAll(selector) {
    return selector === 'button' ? [next] : seats;
}};
const result = eval(EXPRESSION);
process.stdout.write(JSON.stringify({result, clicks}));
""".replace("ACTUAL", json.dumps(actual)).replace("EXPRESSION", json.dumps(expression))
    completed = subprocess.run(
        [node, "-"], input=fixture, text=True, encoding="utf-8",
        capture_output=True, check=True, timeout=10,
    )
    outcome = json.loads(completed.stdout)
    assert outcome["result"]["clicked"] is same_keys
    assert outcome["clicks"] == int(same_keys)


@pytest.mark.asyncio
async def test_already_selected_conflict_is_cleared_then_nonconflicting_pair_is_selected():
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    page = _SeatPage()
    bot.cdp = page
    for seat in page.seats[:2]:
        seat.update(selected=True, available=False)
    conflict = page.seats[1]["key"]
    assert coordinator.claim("showtimes:123", "other:run", [conflict])
    assert not await bot._auto_select_seats()
    assert not page.selected
    assert conflict in bot._seat_blacklist
    assert not bot._stop_requested
    assert not await bot._auto_select_seats()
    assert await bot._auto_select_seats()
    assert len(page.selected) == 2
    assert conflict not in page.selected
    assert page.next_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["top_right", "center_auto", "center_anchor"])
async def test_concurrent_workers_with_independent_snapshots_choose_disjoint_pairs(mode):
    coordinator = SeatCoordinator()
    bots = [_make_bot(coordinator, f"job-{index}:run", mode) for index in range(2)]
    pages = [_SeatPage(), _SeatPage()]
    for bot, page in zip(bots, pages, strict=True):
        bot.cdp = page

    async def choose_pair(bot):
        for _ in range(8):
            if await bot._auto_select_seats():
                return True
        return False

    assert await asyncio.gather(*(choose_pair(bot) for bot in bots)) == [True, True]
    assert all(len(page.selected) == 2 and page.next_count == 1 for page in pages)
    assert pages[0].selected.isdisjoint(pages[1].selected)
    assert coordinator.blocked("showtimes:123", "observer") == (
        pages[0].selected | pages[1].selected
    )
    assert all(coordinator.count_for_job(f"job-{index}") == 2 for index in range(2))


@pytest.mark.asyncio
async def test_lock_failure_retries_a_different_pair_and_replaces_local_claim():
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    page = _SeatPage()
    bot.cdp = page
    assert not await bot._auto_select_seats()
    assert await bot._auto_select_seats()
    failed_pair = page.selected.copy()
    page.lock_failed = True
    assert not await bot._auto_select_seats()
    assert not page.selected
    assert failed_pair <= bot._seat_blacklist
    assert not bot._stop_requested
    # The dismissed dialog is still fading out: the next seats go out right away.
    original = page.evaluate

    async def closing_dialog(expression):
        if expression == flow_module.CLICK_SEAT_ERROR_DIALOG_JS:
            return {"dismissed": False, "closing": True}
        return await original(expression)
    page.evaluate = closing_dialog
    assert not await bot._auto_select_seats()
    assert await bot._auto_select_seats()
    assert page.selected.isdisjoint(failed_pair)
    assert page.next_count == 2
    assert coordinator.blocked("showtimes:123", "observer") == page.selected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "unknown", "stopped"])
async def test_closing_flow_does_not_release_successful_or_uncertain_seats(outcome):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    page = _SeatPage()
    bot.cdp = page
    assert bot._claim_seat_plan([], ["4-3", "4-4"])
    if outcome == "success":
        bot.last_success_info = "Reached ShowTimes confirm order page"
    if outcome == "stopped":
        bot.request_stop()
    await bot.close()
    assert page.closed
    assert coordinator.blocked("showtimes:123", "another:run") == {"4-3", "4-4"}
    assert coordinator.clear_job("job-a")["cleared_count"] == 2


@pytest.mark.asyncio
async def test_close_failure_still_marks_owner_inactive_without_dropping_claims(monkeypatch):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    assert bot._claim_seat_plan([], ["4-3", "4-4"])
    monkeypatch.setattr(bot.cdp, "close", AsyncMock(side_effect=CDPError("connection lost")))
    with pytest.raises(CDPError):
        await bot.close()
    assert coordinator.count_for_job("job-a") == 2
    assert coordinator.clear_job("job-a")["cleared_count"] == 2


@pytest.mark.asyncio
async def test_confirm_order_boundary_with_coordinator_performs_no_dom_or_click(monkeypatch):
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    assert bot._claim_seat_plan([], ["4-3", "4-4"])

    async def ready(**_kwargs):
        return None

    async def read_state():
        return {
            "state": "confirm_order",
            "url": "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
        }

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Confirmation boundary must stop before DOM actions")

    monkeypatch.setattr(bot, "_wait_page_ready", ready)
    monkeypatch.setattr(bot, "_read_state", read_state)
    monkeypatch.setattr(bot, "_wait_for_stable_confirm_order", AsyncMock(return_value=True))
    monkeypatch.setattr(bot.cdp, "evaluate", forbidden)
    monkeypatch.setattr(bot.cdp, "_send", forbidden)
    for method in (
        "_click_popup_confirm", "_handle_no_seat_if_present", "_dismiss_presale_if_present",
        "_click_next_button", "_reload_stale_event_page", "_reload_stale_seat_page",
        "_navigate_to_saved_event_page", "_resume_saved_event_page",
    ):
        monkeypatch.setattr(bot, method, forbidden)
    assert await bot._run_state_machine()
    assert bot.last_success_info == "Reached ShowTimes confirm order page"
    assert coordinator.count_for_job("job-a") == 2


@pytest.mark.parametrize("url", [
    "ws://remote.example:9333/devtools/page/a",
    "ws://127.0.0.1.remote.example:9333/devtools/page/a",
    "https://127.0.0.1:9333/devtools/page/a",
    "wss://localhost:9333/devtools/page/a",
    "file:///devtools/page/a",
])
def test_managed_target_rejects_nonlocal_or_nonwebsocket_url(url):
    bot = _make_bot(SeatCoordinator())
    with pytest.raises(ValueError, match="local Chrome websocket"):
        bot.set_target_websocket(url)
    assert bot._target_websocket == ""


@pytest.mark.asyncio
async def test_exact_target_is_preserved_on_reconnection(monkeypatch):
    bot = _make_bot(SeatCoordinator())
    target_url = "ws://127.0.0.1:9333/devtools/page/managed-exact-target"
    bot.set_target_websocket(target_url)
    connections = []
    attempts = 0

    async def connect(*, cdp_url, page_url_substring):
        connections.append(cdp_url)
        return SimpleNamespace(url="https://www.showtimes.com.tw/ticketing", title="")

    async def send(method, _params):
        if method == "Page.reload":
            raise CDPError("Target needs reconnection")

    async def state_machine():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise CDPError("Temporary target failure")
        return True

    async def close():
        return None

    bot.timing.cdp_recovery_delay_seconds = 0
    monkeypatch.setattr(bot.cdp, "connect", connect)
    monkeypatch.setattr(bot.cdp, "_send", send)
    monkeypatch.setattr(bot.cdp, "close", close)
    monkeypatch.setattr(bot, "_run_state_machine", state_machine)
    assert await bot.run()
    assert connections == [target_url, target_url]


@pytest.mark.asyncio
async def test_closing_error_dialog_is_not_a_new_lock_failure():
    """The dismissed dialog animating out must not trigger another seat change."""
    coordinator = SeatCoordinator()
    bot = _make_bot(coordinator)
    page = _SeatPage()
    bot.cdp = page
    assert not await bot._auto_select_seats()
    assert await bot._auto_select_seats()          # lock sent, in flight
    held = page.selected.copy()
    original = page.evaluate

    async def closing_dialog(expression):
        if expression == flow_module.CLICK_SEAT_ERROR_DIALOG_JS:
            return {"dismissed": False, "closing": True}
        return await original(expression)
    page.evaluate = closing_dialog
    assert await bot._auto_select_seats()          # still waiting on the same lock
    assert page.selected == held and page.next_count == 1
    assert not bot._seat_blacklist
