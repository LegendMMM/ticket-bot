"""The ticket page may open on 電影套票 and keep the normal tickets behind 一般票種."""

import json

import pytest

from tests.test_showtimes_ticket_only import TICKET_PAGE, run_dom
from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.showtimes_takeover import flow
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow

GENERAL, BUNDLE = flow.TICKET_TAB_GENERAL, flow.TICKET_TAB_BUNDLE

TABS = """
const active='rounded-full bg-brand-500 text-white shadow-md', idle='rounded-full text-gray-600';
const tabs=__LABELS__.map((label,i)=>{const t=node(label);t.className=i?idle:active;
  t.click=()=>{clicks.push(label);tabs.forEach(x=>x.className=idle);t.className=active;};return t;});
nodes.push(...tabs); setTimeout=(done)=>done();
"""


def _tabs(*labels):
    return TICKET_PAGE + TABS.replace("__LABELS__", json.dumps(labels))


def test_tabs_are_read_and_opened_by_name():
    result = run_dom(_tabs(BUNDLE, GENERAL, "銀行優惠"), flow.READ_TICKET_TABS_JS,
                     flow._open_ticket_tab_js(GENERAL), flow.READ_TICKET_TABS_JS,
                     flow._open_ticket_tab_js(GENERAL), flow._open_ticket_tab_js("員工預留"))
    before, opened, after, again, missing = result["results"]
    assert before == {"tabs": [BUNDLE, GENERAL, "銀行優惠"], "active": BUNDLE}
    assert after["active"] == GENERAL
    assert opened == again == {"opened": True}
    assert missing == {"opened": False}
    assert result["clicks"] == [GENERAL]    # an open tab is not clicked again


def test_page_without_a_tab_bar_has_no_tabs():
    result = run_dom(TICKET_PAGE + "addCard('全票');", flow.READ_TICKET_TABS_JS)
    assert result["results"] == [{"tabs": [], "active": ""}]


def test_tabs_are_left_alone_on_other_pages():
    result = run_dom(_tabs(BUNDLE, GENERAL) + "location.pathname='/ticketing/cart/selectSeats';",
                     flow.READ_TICKET_TABS_JS, flow._open_ticket_tab_js(GENERAL))
    assert result["results"] == [{"tabs": [], "active": ""}, {"opened": False}]
    assert result["clicks"] == []


CHOOSER = """
const box=node(''), cancel=node('取消'), confirm=node('__LABEL__');
confirm.disabled=__DISABLED__; confirm.parentElement=box; box.querySelectorAll=()=>[cancel,confirm];
nodes.push(cancel,confirm);
"""


@pytest.mark.parametrize("label,disabled,clicked,accepted", [
    ("確認加入", False, "確認加入", True),
    ("請完成選擇", True, "取消", False),
    ("確認選擇", True, "取消", False),
])
def test_meal_chooser_is_accepted_only_when_nothing_is_left_to_choose(label, disabled, clicked, accepted):
    setup = CHOOSER.replace("__LABEL__", label).replace("__DISABLED__", json.dumps(disabled))
    result = run_dom(TICKET_PAGE + setup, flow.ANSWER_MEAL_CHOOSER_JS)
    assert result["results"] == [{"open": True, "accepted": accepted}]
    assert result["clicks"] == [clicked]


def test_no_meal_chooser_means_no_click():
    result = run_dom(TICKET_PAGE + "addCard('全票');nodes.push(node('取消'));", flow.ANSWER_MEAL_CHOOSER_JS)
    assert result["results"] == [{"open": False}]
    assert result["clicks"] == []


class TicketPage:
    """Fake page: products per tab, and bundles whose "+" opens a meal chooser."""

    def __init__(self, tabs, needs_meal=(), hidden_bundle=None):
        self.tabs = tabs
        self.active = next(iter(tabs))
        self.needs_meal = set(needs_meal)
        self.hidden_bundle = hidden_bundle
        self.hidden_checks = 0
        self.quantity = {name: 0 for names in [*tabs.values(), hidden_bundle or []] for name in names}
        self.chooser = False
        self.opened = []

    async def evaluate(self, expr):
        names = self.tabs[self.active]
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": list(self.tabs) if len(self.tabs) > 1 else [], "active": self.active}
        if expr == flow.READ_TICKET_ROWS_JS:
            return [{"rowId": str(i), "identity": name, "quantity": self.quantity[name]}
                    for i, name in enumerate(names)]
        if expr == flow.OPEN_HIDDEN_BUNDLE_TAB_JS:
            self.hidden_checks += 1
            if self.hidden_bundle:
                self.tabs, self.hidden_bundle = {BUNDLE: self.hidden_bundle}, None
                self.active = BUNDLE
                return {"opened": True}
            return {"opened": False}
        if expr == flow.ANSWER_MEAL_CHOOSER_JS:
            was_open, self.chooser = self.chooser, False
            return {"open": was_open, "accepted": False}
        for label in self.tabs:
            if expr == flow._open_ticket_tab_js(label):
                self.active = label
                self.opened.append(label)
                return {"opened": True}
        for i, name in enumerate(names):
            for target in range(4):
                if expr == flow._set_ticket_quantity_js(i, target, name):
                    if name in self.needs_meal:
                        self.chooser = True
                    else:
                        self.quantity[name] = target
                    return {"changed": True, "quantity": self.quantity[name]}
        pytest.fail(f"Unexpected page operation: {expr[:80]}")


def _bot(monkeypatch, page, *, ticket_type="full", fallback=0):
    config = AppConfig()
    config.showtimes.ticket_type = ticket_type
    config.showtimes.ticket_fallback_index = fallback
    bot = ShowtimesTakeoverFlow(
        config, EventConfig(name="test", platform="showtimes", url="", ticket_count=2))
    monkeypatch.setattr(bot.cdp, "evaluate", page.evaluate)
    monkeypatch.setattr(flow, "_BUNDLE_FALLBACK_SETTLE_SECONDS", 0.0)
    return bot


async def _choose(bot, tries=6):
    for _ in range(tries):
        if await bot._set_ticket_quantity():
            return True
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("tabs,chosen", [
    ({BUNDLE: ["沙蟲套票", "米花桶套票"], GENERAL: ["愛心票", "全票"]}, "全票"),
    ({BUNDLE: ["沙蟲套票"], GENERAL: ["愛心票", "活動票"]}, "活動票"),
    ({BUNDLE: ["湯屋宴席場套票"], GENERAL: ["愛心票"]}, "湯屋宴席場套票"),
    ({GENERAL: ["全票"], "銀行優惠": ["刷卡優惠票"]}, "全票"),
])
async def test_full_ticket_comes_from_the_right_tab(monkeypatch, tabs, chosen):
    page = TicketPage(tabs)
    bot = _bot(monkeypatch, page)
    assert await _choose(bot) is True
    assert {name: n for name, n in page.quantity.items() if n} == {chosen: 2}


@pytest.mark.asyncio
async def test_tabs_do_not_flip_back_and_forth_while_a_bundle_is_chosen(monkeypatch):
    page = TicketPage({BUNDLE: ["湯屋宴席場套票"], GENERAL: ["愛心票"]})
    bot = _bot(monkeypatch, page)
    assert await _choose(bot) is True
    assert await _choose(bot) is True
    assert page.opened.count(GENERAL) == 1


@pytest.mark.asyncio
async def test_chosen_fallback_position_counts_on_the_first_tab(monkeypatch):
    page = TicketPage({BUNDLE: ["A套票", "B套票"], GENERAL: ["愛心票", "活動票"]})
    bot = _bot(monkeypatch, page, fallback=2)
    assert await _choose(bot) is True
    assert page.quantity["B套票"] == 2


@pytest.mark.asyncio
async def test_bundle_that_needs_a_meal_choice_is_skipped(monkeypatch):
    page = TicketPage({BUNDLE: ["A套票", "B套票"], GENERAL: ["愛心票"]}, needs_meal=["A套票"])
    bot = _bot(monkeypatch, page)
    assert await _choose(bot) is True
    assert page.quantity["B套票"] == 2
    assert not page.chooser


@pytest.mark.asyncio
async def test_only_meal_bundles_left_asks_the_user_once(monkeypatch):
    page = TicketPage({BUNDLE: ["A套票"], GENERAL: ["愛心票"]}, needs_meal=["A套票"])
    bot = _bot(monkeypatch, page)
    warnings = []
    monkeypatch.setattr(bot, "_warn", warnings.append)
    assert await _choose(bot) is False
    assert len(warnings) == 1 and "餐點" in warnings[0]
    assert not any(page.quantity.values())


EMPTY_PAGE = """
const message=node('無可選擇的票種'); message.textContent='無可選擇的票種';
let shown=__SHOWN__; const sent=[];
const tab={memoizedState:'ticket',next:null,queue:{dispatch:(value)=>{sent.push(value);clicks.push(value);shown=false;}}};
message['__reactFiber$x']={memoizedProps:{},return:{memoizedProps:{ticketTypes:__TYPES__},
  memoizedState:{memoizedState:{},queue:null,next:tab},return:null}};
const before=document.querySelectorAll;
document.querySelectorAll=(selector)=>selector==='p'?(shown?[message]:[]):before.call(document,selector);
setTimeout=(done)=>done();
"""


@pytest.mark.parametrize("shown,types,opened", [
    (True, [{"isPackageTicket": True}], True),
    (True, [], False),                                                  # really nothing on sale
    (True, [{"isPackageTicket": True, "isBankTicket": True}], False),   # not under 電影套票
    (False, [{"isPackageTicket": True}], False),                        # the page is fine
])
def test_hidden_bundle_tab_is_opened_only_when_the_page_is_stuck(shown, types, opened):
    setup = EMPTY_PAGE.replace("__SHOWN__", json.dumps(shown)).replace("__TYPES__", json.dumps(types))
    result = run_dom(TICKET_PAGE + setup, flow.OPEN_HIDDEN_BUNDLE_TAB_JS)
    assert result["results"] == [{"opened": opened}]
    assert result["clicks"] == (["package"] if opened else [])


@pytest.mark.asyncio
async def test_bundle_only_showtime_with_no_tab_bar_is_chosen(monkeypatch):
    page = TicketPage({GENERAL: []}, hidden_bundle=["新年連映場套票"])
    bot = _bot(monkeypatch, page)
    assert await _choose(bot) is True
    assert page.quantity["新年連映場套票"] == 2
    assert page.hidden_checks == 1
