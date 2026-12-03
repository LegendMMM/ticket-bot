from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.miramar_takeover import dom
from ticket_bot.miramar_takeover import flow as flow_module
from ticket_bot.miramar_takeover.flow import MiramarFlow, select_target
from ticket_bot.miramar_takeover.flow import payment_matches
from ticket_bot.miramar_takeover.models import MiramarConfig
from ticket_bot.miramar_takeover.engine import MiramarNavigationPending


TARGET_URL = (
    "https://www.miramarcinemas.tw/Booking/TicketType"
    "?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203"
)
BOOKING = {"movie": "測試直播場", "date": "2026/10/25", "time": "14:45"}


def tickets(value=0, **changes):
    return {
        "state": "tickets", "url": TARGET_URL, **BOOKING,
        "tickets": [{
            "name": "活動票", "select_id": "ticket_type_select_0138", "value": value,
            "options": list(range(7)), "disabled": False, "seats_per_ticket": 1,
        }],
        "concessions_selected": False, **changes,
    }


def seats(*, selected=(), available=True, **changes):
    return {
        "state": "seats", **BOOKING, "ticket_count": 1,
        "seats": [{
            "key": f"1:G:{number}", "label": f"G{number}", "row": "G",
            "number": number, "x": number * 20, "y": 100, "grid_row": 6,
            "grid_col": number, "area": "1", "available": available,
            "selected": number in selected,
        } for number in range(10, 15)],
        **changes,
    }


def confirmation(**changes):
    return {
        "state": "confirmation", **BOOKING, "summary": ["test summary"],
        "confirmed_seats": ["G12"], "total":1470, "terms_accepted":True, "contact_ready":True, **changes,
    }


def payment(**changes):
    return {"state":"payment", "merchant":"美麗華娛樂股份有限公司", "payment_order_present":True,
            "payment_amount":1470, "payment_items":["(IMAX)測試直播場 活動票 1450 新台幣 x 1", "BookingFee 20 新台幣 x 1"], **changes}


class FakeEngine:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.last = None
        self.actions = []
        self.closed = False
        self.read_count = 0
        self.action_results = []
        self.dialog_armed = False

    def arm_confirmation_dialog(self, value):
        self.dialog_armed = value

    async def evaluate(self, script):
        if script == dom.READ_STATE_JS:
            self.read_count += 1
            assert self.read_count < 100, "Workflow repeated reads without reaching a boundary"
            if self.snapshots:
                self.last = self.snapshots.pop(0)
            if isinstance(self.last, Exception):
                raise self.last
            return deepcopy(self.last)
        assert "const p=" in script, "Unexpected browser action"
        payload = json.JSONDecoder().raw_decode(script.split("const p=", 1)[1])[0]
        kind = (
            "confirmation" if "summary" in payload
            else "set_ticket" if "select_id" in payload and "handler=" not in script
            else "click_seat" if "key" in payload
            else "next" if "handler=" in script
            else "reload" if "location.reload" in script
            else "navigate"
        )
        self.actions.append((kind, payload))
        result = self.action_results.pop(0) if self.action_results else True
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self):
        self.closed = True


def setup_flow(monkeypatch, snapshots, **config):
    engine = FakeEngine(snapshots)
    clock = SimpleNamespace(now=0.0)
    clock.time = lambda: clock.now
    monkeypatch.setattr(flow_module, "asyncio", SimpleNamespace(get_running_loop=lambda: clock))
    connections = []

    async def connect(instance):
        connections.append(instance)

    monkeypatch.setattr(flow_module, "connect_browser", connect)
    reports = []
    bot = MiramarFlow(MiramarConfig(target_url=TARGET_URL, **config), reports.append, engine=engine)

    async def pause(seconds):
        clock.now += seconds

    bot._pause = pause
    return bot, engine, reports, clock, connections


@pytest.mark.asyncio
async def test_complete_flow_stops_at_verified_payment_without_paying(monkeypatch):
    bot, engine, reports, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(12,)), confirmation(), payment(),
    ])
    result = await bot.run()
    assert result["status"] == "awaiting_payment"
    assert result["details"]["summary"] == ["test summary"]
    assert [(kind, payload.get("stage")) for kind, payload in engine.actions] == [
        ("set_ticket", None), ("next", "tickets"), ("click_seat", None), ("next", "seats"), ("confirmation", None),
    ]
    assert engine.actions[2][1]["key"] == "1:G:12"
    assert not any(report["status"] == "success" for report in reports)
    assert engine.closed


@pytest.mark.asyncio
async def test_wrong_session_is_rejected_before_ticket_mutation(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(url=TARGET_URL.replace("437203", "437204"))])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert "目標場次" in result["message"]
    assert engine.actions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [seats(), confirmation()])
async def test_starting_after_ticket_page_does_not_adopt_an_unverified_booking(monkeypatch, state):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [state])
    assert (await bot.run())["status"] == "needs_attention"
    assert engine.actions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [
    {"movie": "其他電影"}, {"date": "2026/10/26"}, {"time": "15:45"},
])
async def test_changed_booking_after_ticket_submit_is_not_touched(monkeypatch, changed):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(), tickets(1), seats(**changed)])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next"]


@pytest.mark.asyncio
async def test_wrong_confirmation_fingerprint_is_not_reported_as_target_handoff(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(12,)), confirmation(time="15:45"),
    ])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert len(engine.actions) == 4


@pytest.mark.asyncio
async def test_same_fingerprint_confirmation_without_submitted_seats_is_rejected(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(), tickets(1), confirmation()])
    assert (await bot.run())["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next"]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed_seats", [[], ["G11"], ["G12", "G13"]])
async def test_confirmation_with_different_seats_is_not_reported_as_target_handoff(monkeypatch, confirmed_seats):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(12,)),
        confirmation(confirmed_seats=confirmed_seats),
    ])
    assert (await bot.run())["status"] == "needs_attention"
    assert len(engine.actions) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("last_page", [tickets(1), {"state": "loading"}])
async def test_ticket_next_timeout_never_repeats_submission(monkeypatch, last_page):
    bot, engine, _, clock, _ = setup_flow(monkeypatch, [tickets(), tickets(1), last_page])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert clock.now >= 20
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next"]


@pytest.mark.asyncio
async def test_seat_next_timeout_never_repeats_submission(monkeypatch):
    bot, engine, _, clock, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(12,)),
    ])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert clock.now >= 20
    assert [(kind, payload.get("stage")) for kind, payload in engine.actions] == [
        ("set_ticket", None), ("next", "tickets"), ("click_seat", None), ("next", "seats"),
    ]


@pytest.mark.asyncio
async def test_existing_manual_selection_stops_automatic_selection(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(), tickets(1), seats(selected=(10,))])
    assert (await bot.run())["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next"]


@pytest.mark.asyncio
async def test_manual_mode_waits_then_submits_selected_seat_without_clicking(monkeypatch):
    bot, engine, reports, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(10,)), seats(selected=(10,)),
        confirmation(confirmed_seats=["G10"]), payment(),
    ], seat_mode="manual")
    assert (await bot.run())["status"] == "awaiting_payment"
    assert "waiting_manual_seats" in [report["status"] for report in reports]
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next", "next", "confirmation"]
    assert engine.actions[-2][1]["keys"] == ["1:G:10"]


@pytest.mark.asyncio
async def test_anchor_setting_changes_selected_seat_from_center(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(10,)), confirmation(confirmed_seats=["G10"]), payment(),
    ], anchor="G10")
    assert (await bot.run())["status"] == "awaiting_payment"
    assert engine.actions[2][1]["key"] == "1:G:10"


@pytest.mark.asyncio
async def test_failed_seat_click_stops_without_next_or_retry(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(), tickets(1), seats()])
    engine.action_results = [True, True, False]
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next", "click_seat"]


@pytest.mark.asyncio
async def test_seat_readback_mismatch_stops_before_submit(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(11,)),
    ])
    assert (await bot.run())["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next", "click_seat"]


@pytest.mark.asyncio
async def test_ticket_readback_mismatch_stops_before_submit(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(), tickets(0)])
    assert (await bot.run())["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["set_ticket"]


@pytest.mark.asyncio
async def test_other_ticket_or_concession_prevents_mutation(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [tickets(concessions_selected=True)])
    assert (await bot.run())["status"] == "needs_attention"
    assert engine.actions == []


@pytest.mark.asyncio
async def test_login_handoff_is_read_only(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [{"state": "login_required"}])
    assert (await bot.run())["status"] == "login_required"
    assert engine.actions == []
    assert engine.closed


@pytest.mark.asyncio
async def test_cdp_failure_reports_attention_and_closes_connection(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [CDPError("disconnected")])
    assert (await bot.run())["status"] == "needs_attention"
    assert engine.actions == []
    assert engine.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [{}, {"state": "unexpected_new_route"}])
async def test_unknown_snapshot_schema_stops_instead_of_polling_without_delay(monkeypatch, snapshot):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [snapshot])
    assert (await bot.run())["status"] == "needs_attention"
    assert engine.actions == []
    assert engine.read_count == 1


@pytest.mark.asyncio
async def test_no_seats_waits_beyond_old_limit_until_user_stops(monkeypatch):
    bot, engine, reports, clock, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(available=False),
    ], wait_seconds=5)
    async def pause(seconds):
        clock.now += seconds
        if engine.last and engine.last.get("state") == "seats":
            clock.now += 7201
            if clock.now > 14400:
                bot.request_stop()
    bot._pause = pause
    assert (await bot.run())["status"] == "stopped"
    assert clock.now > 14400
    assert "waiting_seats" in [report["status"] for report in reports]
    assert all(kind in {"set_ticket", "next", "reload"} for kind, _ in engine.actions)


@pytest.mark.asyncio
async def test_stopped_before_start_does_not_connect_or_mutate(monkeypatch):
    bot, engine, _, _, connections = setup_flow(monkeypatch, [tickets()])
    bot.request_stop()
    assert (await bot.run())["status"] == "stopped"
    assert connections == []
    assert engine.actions == []


def test_tab_selector_requires_exactly_one_official_target_on_own_port():
    target = {
        "type": "page", "url": TARGET_URL, "id": "miramar",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/page/miramar",
    }
    assert select_target([target]) == target["webSocketDebuggerUrl"]
    with pytest.raises(ValueError):
        select_target([target, dict(target, id="other")])
    with pytest.raises(ValueError):
        select_target([dict(target, webSocketDebuggerUrl="ws://127.0.0.1:9333/devtools/page/miramar")])
    with pytest.raises(ValueError):
        select_target([dict(target, url="https://www.miramarcinemas.tw.example.com/")])


def through_seats():
    return [tickets(), tickets(1), seats(), seats(selected=(12,))]


@pytest.mark.asyncio
async def test_confirmation_waits_for_contact_then_auto_terms_and_verified_payment(monkeypatch):
    bot, engine, reports, _, _ = setup_flow(monkeypatch, through_seats() + [
        confirmation(contact_ready=False), confirmation(terms_accepted=False),
        {"state":"payment_redirect"}, None, {"state":"loading"}, payment(),
    ])
    result = await bot.run()
    assert result["status"] == "awaiting_payment"
    assert result["details"]["amount"] == 1470
    assert result["details"]["seats"] == ["G12"]
    assert "awaiting_confirmation" in [r["status"] for r in reports]
    assert [k for k, _ in engine.actions].count("confirmation") == 1
    assert engine.dialog_armed is False


@pytest.mark.asyncio
async def test_missing_contact_remains_stoppable(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, through_seats() + [confirmation(contact_ready=False)])
    original_pause = bot._pause

    async def stop_at_review(seconds):
        if bot._last_status[0] == "awaiting_confirmation":
            bot.request_stop()
        await original_pause(seconds)

    bot._pause = stop_at_review
    assert (await bot.run())["status"] == "stopped"
    assert len(engine.actions) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [confirmation(), {"state":"payment_redirect"}, {"state":"loading"}])
async def test_confirmation_submission_never_repeats_on_delayed_transition(monkeypatch, last):
    bot, engine, _, clock, _ = setup_flow(monkeypatch, through_seats() + [confirmation(), last])
    assert (await bot.run())["status"] == "needs_attention"
    assert clock.now >= 45
    assert [k for k, _ in engine.actions].count("confirmation") == 1


@pytest.mark.asyncio
async def test_unknown_submission_result_never_repeats(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, through_seats() + [confirmation(), payment()])
    engine.action_results = [True]*4 + [CDPError("ambiguous")]
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert "結果不確定" in result["message"]
    assert [k for k, _ in engine.actions].count("confirmation") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [{"summary":["changed"]}, {"total":1471}, {"total":None}])
async def test_changed_confirmation_summary_or_amount_does_not_submit(monkeypatch, changed):
    bot, engine, _, _, _ = setup_flow(monkeypatch, through_seats() + [
        confirmation(contact_ready=False), confirmation(**changed),
    ])
    assert (await bot.run())["status"] == "needs_attention"
    assert len(engine.actions) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"merchant":"other"}, {"payment_amount":1471}, {"payment_amount":"1470"},
    {"payment_order_present":False}, {"payment_items":[]},
    {"payment_items":["其他電影 活動票 1450 新台幣 x 1", "BookingFee 20 新台幣 x 1"]},
    {"payment_items":["測試直播場 活動票 1450 新台幣 x 2", "BookingFee 20 新台幣 x 1"]},
    {"payment_items":["測試直播場 其他票 1450 新台幣 x 1", "BookingFee 20 新台幣 x 1"]},
    {"payment_items":["測試直播場 活動票 1400 新台幣 x 1", "BookingFee 20 新台幣 x 1"]},
])
async def test_payment_order_mismatch_is_not_success(monkeypatch, changes):
    bot, _, reports, _, _ = setup_flow(monkeypatch, through_seats() + [confirmation(), payment(**changes)])
    assert (await bot.run())["status"] == "needs_attention"
    assert not any(r["status"] == "awaiting_payment" for r in reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [payment(), {"state":"payment_redirect"}])
async def test_starting_on_payment_cannot_adopt_unknown_order(monkeypatch, page):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [page])
    assert (await bot.run())["status"] == "needs_attention"
    assert engine.actions == []


@pytest.mark.parametrize("full_movie,item_movie,expected", [
    ("惡靈古堡：爆發夜 RESIDENT EVIL", "惡靈古堡：爆發夜", True),
    ("測試直播場 續集", "測試直播場", False),
    ("測試直播場 PART 2 續集", "測試直播場", False),
    ("BTS WORLD TOUR", "BTS WORLD", False),
    ("BTS WORLD TOUR", "BTS WORLD TOUR", True),
])
def test_payment_movie_requires_exact_title_or_observed_bilingual_suffix(full_movie,item_movie,expected):
    page = payment(payment_items=[f"(IMAX){item_movie} 活動票 1450 新台幣 x 1", "BookingFee 20 新台幣 x 1"])
    assert payment_matches(page,{"movie":full_movie},MiramarConfig(target_url=TARGET_URL),1470) is expected


@pytest.mark.asyncio
async def test_context_lost_after_confirmation_only_reads_until_verified_payment(monkeypatch):
    bot, engine, reports, _, _ = setup_flow(monkeypatch, through_seats() + [confirmation(), payment()])
    engine.action_results = [True]*4 + [None]
    assert (await bot.run())["status"] == "awaiting_payment"
    assert [k for k, _ in engine.actions].count("confirmation") == 1
    assert any("結果尚待核對" in r["message"] for r in reports)


@pytest.mark.asyncio
async def test_navigation_cdp_error_during_submit_and_read_only_rechecks_payment(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, through_seats() + [
        confirmation(), MiramarNavigationPending("navigating"), payment(),
    ])
    engine.action_results = [True]*4 + [MiramarNavigationPending("navigating")]
    assert (await bot.run())["status"] == "awaiting_payment"
    assert [k for k, _ in engine.actions].count("confirmation") == 1


@pytest.mark.asyncio
async def test_delayed_confirmation_total_waits_then_submits_unchecked_terms(monkeypatch):
    bot, engine, reports, _, _ = setup_flow(monkeypatch, through_seats() + [
        confirmation(total=None,terms_accepted=False), confirmation(terms_accepted=False), payment(),
    ])
    assert (await bot.run())["status"] == "awaiting_payment"
    assert any(r["status"] == "checking_confirmation" for r in reports)
    assert [k for k, _ in engine.actions].count("confirmation") == 1


@pytest.mark.asyncio
async def test_missing_confirmation_total_times_out_without_terms_or_submit(monkeypatch):
    bot, engine, _, clock, _ = setup_flow(monkeypatch, through_seats() + [confirmation(total=None)])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert "未能讀取" in result["message"]
    assert clock.now >= 20
    assert len(engine.actions) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('intermediate', ['wrong_site', 'unknown'])
async def test_confirmation_redirect_waits_for_verified_payment_after_intermediate_document(monkeypatch, intermediate):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(12,)), confirmation(),
        {'state': intermediate}, {'state': 'loading'}, payment(),
    ])
    assert (await bot.run())['status'] == 'awaiting_payment'
    assert len([kind for kind, _ in engine.actions if kind == 'confirmation']) == 1


@pytest.mark.asyncio
async def test_unrecognized_redirect_is_bounded_without_repeat_submission(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(), tickets(1), seats(), seats(selected=(12,)), confirmation(), {'state': 'wrong_site'},
    ])
    result = await bot.run()
    assert result['status'] == 'needs_attention'
    assert '付款轉址' in result['message']
    assert len([kind for kind, _ in engine.actions if kind == 'confirmation']) == 1


def test_screenshot_digger_payment_matches_expected_order():
    config = MiramarConfig(target_url=TARGET_URL)
    page = payment(payment_amount=580, payment_items=[
        '(IMAX)挖掘者_特別場 活動票 560 新台幣 x 1', 'BookingFee 20 新台幣 x 1'])
    assert payment_matches(page, {'movie': '挖掘者_特別場 DIGGER_SPECIAL'}, config, 580)


@pytest.mark.asyncio
@pytest.mark.parametrize('closed', [
    {'state': 'unavailable', 'url': TARGET_URL},
    tickets(tickets=[]),
    tickets(tickets=[{'name':'活動票', 'value':0, 'disabled':True}]),
    tickets(tickets=[{'name':'活動票', 'value':0, 'options':[0]}]),
])
async def test_wait_for_ticket_opening_then_complete(monkeypatch, closed):
    bot, engine, reports, _, _ = setup_flow(monkeypatch, [closed,
        tickets(), tickets(1), seats(), seats(selected=(12,)), confirmation(), payment()])
    assert (await bot.run())['status'] == 'awaiting_payment'
    assert engine.actions[0][0] == 'reload'
    assert engine.actions[0][1]['stage'] == 'tickets'
    assert any(r['status'] == 'waiting_tickets' for r in reports)


@pytest.mark.asyncio
async def test_wait_for_activity_ticket_does_not_choose_other_type(monkeypatch):
    other = tickets(tickets=[{'name':'全票','value':0,'options':[0,1]}])
    bot, engine, _, _, _ = setup_flow(monkeypatch, [other])
    async def stop_on_pause(seconds):
        bot.request_stop()
    bot._pause = stop_on_pause
    assert (await bot.run())['status'] == 'stopped'
    assert engine.actions == []


@pytest.mark.asyncio
async def test_unavailable_wrong_session_is_not_refreshed(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        {'state':'unavailable','url':TARGET_URL.replace('437203','437204')}])
    assert (await bot.run())['status'] == 'needs_attention'
    assert engine.actions == []


@pytest.mark.asyncio
async def test_waiting_tickets_preserves_existing_selection(monkeypatch):
    bot, engine, _, _, _ = setup_flow(monkeypatch, [
        tickets(tickets=[{'name':'全票','value':1,'options':[0,1]}])])
    assert (await bot.run())['status'] == 'needs_attention'
    assert engine.actions == []
