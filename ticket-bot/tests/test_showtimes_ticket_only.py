"""Concession skip guards and opt-in seat URL fallback regressions."""
import json
import shutil
import subprocess

import pytest

from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow


DOM = r"""
const fs=require('node:fs'), vm=require('node:vm');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
const nodes=[], cards=[], clicks=[];
function node(label, card=null) {
  return {innerText:label, disabled:false, parentElement:null,
    getBoundingClientRect(){return {width:30,height:this.hidden?0:30,top:100,left:nodes.indexOf(this)*40};},
    getAttribute(){return null;}, closest(){return card;}, querySelector(){return null;},
    scrollIntoView(){}, click(){clicks.push(label);}};
}
function addCard(label,quantity=0,hidden=false) {
  const card=node(label); card.hidden=hidden; card.qty=quantity;
  const controls=node(''); const qty=node('');
  Object.defineProperty(qty,'innerText',{get:()=>String(card.qty)});
  Object.defineProperty(controls,'innerText',{get:()=>`- ${card.qty} +`});
  Object.defineProperty(card,'innerText',{get:()=>`${label} - ${card.qty} +`});
  const minus=node('-',card), plus=node('+',card);
  plus.parentElement=minus.parentElement=controls; controls.parentElement=card;
  controls.querySelectorAll=s=>s==='button'?[minus,plus]:[qty];
  plus.click=()=>{clicks.push(label);card.qty++;}; minus.click=()=>{card.qty--;};
  nodes.push(minus,plus); cards.push(card); return card;
}
const context={location:{pathname:'/ticketing/cart/selectTicketTypes/123'},
  document:{body:{},querySelectorAll:s=>s==='button'||s.startsWith('button,')?nodes:[]},
  getComputedStyle:()=>({display:'block',visibility:'visible',opacity:'1'}),
  MutationObserver:class{observe(){} disconnect(){}},setTimeout:()=>{},
  nodes,cards,clicks,addCard,node};
context.window=context;
vm.createContext(context);
(async()=>{
  vm.runInContext(input.setup,context);
  const results=[];
  for(const script of input.scripts) results.push(await vm.runInContext(script,context));
  process.stdout.write(JSON.stringify({results,clicks,quantities:cards.map(c=>c.qty)}));
})().catch(e=>{console.error(e);process.exit(1);});
"""


def run_dom(setup, *scripts):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for isolated DOM regression")
    result = subprocess.run([node, "-e", DOM], input=json.dumps({"setup": setup, "scripts": scripts}),
                            text=True, capture_output=True, encoding="utf-8", check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize("route", ["/ticketing/cart/selectSeats", "/ticketing/cart/confirmOrder"])
def test_quantity_never_touches_other_routes(route):
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(f"addCard('全票');location.pathname={json.dumps(route)};",
                     flow._set_ticket_quantity_js(0, 1))
    assert result["clicks"] == []


@pytest.mark.parametrize("quantity", [0, 1])
def test_concessions_only_skips_when_all_quantities_zero(quantity):
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(f"location.pathname='/ticketing/cart/selectConcessions';addCard('套餐',{quantity});"
                     "nodes.push(node('繼續加購'),node('下一步'));", flow.SKIP_CONCESSIONS_JS)
    assert result["clicks"] == (["下一步"] if quantity == 0 else [])


def test_concession_popup_never_accepted_by_generic_confirmation():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom("location.pathname='/ticketing/cart/selectConcessions';nodes.push(node('確認加購'));",
                     flow.READ_POPUP_CONFIRM_BUTTON_JS)
    assert result["results"] == [None]
    assert result["clicks"] == []


@pytest.mark.parametrize("label,clicked", [("下一步", False), ("不加購", True)])
def test_concessions_without_quantity_evidence_requires_explicit_skip(label, clicked):
    from ticket_bot.showtimes_takeover import flow
    result = run_dom("location.pathname='/ticketing/cart/selectConcessions';"
                     f"nodes.push(node({json.dumps(label)}));", flow.SKIP_CONCESSIONS_JS)
    assert bool(result["clicks"]) is clicked


@pytest.mark.parametrize("quantity", ["0", "1", "unknown"])
def test_concessions_select_quantity_is_verified(quantity):
    from ticket_bot.showtimes_takeover import flow
    result = run_dom("location.pathname='/ticketing/cart/selectConcessions';"
                     "nodes.push(node('下一步'));const qty=node('');qty.tagName='SELECT';"
                     f"qty.value={json.dumps(quantity)};"
                     "const original=document.querySelectorAll;"
                     "document.querySelectorAll=s=>s.includes(',select')?[qty]:original(s);",
                     flow.SKIP_CONCESSIONS_JS)
    assert result["clicks"] == (["下一步"] if quantity == "0" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("submitted,action", [(False,"retry-ticket"),(True,"wait-ticket"),(True,"")])
async def test_url_fallback_requires_actual_submission_and_explicit_failure(monkeypatch, submitted, action):
    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(name="test", platform="showtimes", url="", ticket_count=1))
    bot._seat_url_fallback_enabled = True
    url = "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123"
    bot._ticket_submission_url = url if submitted else ""
    bot._ticket_submission_context = {"heading":"電影", "session":"10/2819:00", "venue":"秀泰影城"}
    async def forbidden(_):
        pytest.fail("Must not navigate before confirmed failed submission")
    monkeypatch.setattr(bot.cdp,"evaluate",forbidden)
    assert await bot._try_seat_url_fallback(url, action) is False


@pytest.mark.asyncio
async def test_url_fallback_only_once_and_checks_exact_context(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(name="test", platform="showtimes", url="", ticket_count=1))
    bot._seat_url_fallback_enabled = True
    url = "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123"
    bot._ticket_submission_url = url
    bot._ticket_submission_context = {"heading":"電影", "session":"10/2819:00", "venue":"秀泰影城"}
    calls=[]
    async def evaluate(script):
        calls.append(script)
        if script == flow.READ_SEAT_MAP_JS:
            return {"routeOk":True,"mapReady":True,"requiredFromPage":1}
        if script == flow.READ_FALLBACK_CONTEXT_JS:
            return {**bot._ticket_submission_context,"heading":"另一部電影"}
        return {"scheduled":True}
    monkeypatch.setattr(bot.cdp,"evaluate",evaluate)
    assert await bot._try_seat_url_fallback(url,"retry-ticket") is True
    assert await bot._try_seat_url_fallback(url,"retry-ticket") is False
    assert len(calls)==1
    other_url = url.replace("123", "456")
    bot._ticket_submission_url = other_url
    assert await bot._try_seat_url_fallback(other_url,"retry-ticket") is False
    assert await bot._check_seat_url_arrival("select_seats") is True
    assert bot._stop_requested


@pytest.mark.asyncio
async def test_slow_url_navigation_keeps_identity_guard(monkeypatch):
    import asyncio
    from ticket_bot.showtimes_takeover import flow
    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(name="test", platform="showtimes", url="", ticket_count=1))
    bot._seat_url_pending = True
    bot._seat_url_started_at = asyncio.get_running_loop().time() - 3
    async def no_wait(_):
        pass
    monkeypatch.setattr(flow.asyncio, "sleep", no_wait)
    assert await bot._check_seat_url_arrival("select_ticket_types") is True
    assert bot._seat_url_pending
    assert not bot._stop_requested
    bot._seat_url_started_at -= 30
    assert await bot._check_seat_url_arrival("select_ticket_types") is True
    assert bot._seat_url_pending and bot._stop_requested


@pytest.mark.parametrize("path", ["/ticketing/cart/selectConcessions","/ticketing/cart/confirmOrder","/ticketing/cart/selectSeats"])
def test_url_navigation_rejects_changed_route(path):
    from ticket_bot.showtimes_takeover import flow
    script=flow.NAVIGATE_SEATS_AFTER_FAILURE_JS.replace("__EXPECTED_URL__",json.dumps("https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123"))
    result=run_dom(f"location.pathname={json.dumps(path)};location.href='https://www.showtimes.com.tw'+location.pathname;",script)
    assert result["results"]==[{"scheduled":False}]


# --- Pure movie ticket only -------------------------------------------------

TICKET_PAGE = "location.pathname='/ticketing/cart/selectTicketTypes/123';"


def _read_rows(setup):
    from ticket_bot.showtimes_takeover import flow
    return run_dom(TICKET_PAGE + setup, flow.READ_TICKET_ROWS_JS)["results"][0]


def test_read_rows_exposes_identity_without_quantity_controls():
    rows = _read_rows("addCard('吉伊卡哇鑰匙圈套票');addCard('全票',1);")
    assert [r["identity"] for r in rows] == ["吉伊卡哇鑰匙圈套票", "全票"]
    assert [r["quantity"] for r in rows] == [0, 1]


def test_read_rows_ignores_add_on_text_buttons():
    rows = _read_rows("addCard('全票');nodes.push(node('加購'),node('加入購物車'));")
    assert [r["identity"] for r in rows] == ["全票"]


def test_read_rows_returns_nothing_outside_ticket_page():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom("location.pathname='/ticketing/cart/selectSeats';addCard('全票');",
                     flow.READ_TICKET_ROWS_JS)
    assert result["results"] == [[]]


def test_set_quantity_clicks_only_the_named_movie_ticket():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(TICKET_PAGE + "addCard('特別場套票');addCard('全票');",
                     flow._set_ticket_quantity_js(1, 1, "全票"))
    assert result["clicks"] == ["全票"]
    assert result["quantities"] == [0, 1]
    assert result["results"][0]["reason"] == "ready"


def test_set_quantity_follows_identity_when_rows_reorder():
    from ticket_bot.showtimes_takeover import flow
    # rowId 0 was "全票" when read, but the page re-rendered with a bundle first.
    result = run_dom(TICKET_PAGE + "addCard('特別場套票');addCard('全票');",
                     flow._set_ticket_quantity_js(0, 1, "全票"))
    assert result["clicks"] == ["全票"]
    assert result["quantities"] == [0, 1]


def test_set_quantity_refuses_when_identity_is_gone():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(TICKET_PAGE + "addCard('特別場套票');",
                     flow._set_ticket_quantity_js(0, 1, "全票"))
    assert result["clicks"] == []
    assert result["results"][0]["reason"] == "row-mismatch"


@pytest.mark.parametrize("labels,expected", [
    (["$1,600 連映場 本場次為特殊活動", "$800 愛心連映場 此票種須於開演前"], "0"),
    (["$800 愛心連映場", "$1,600 連映場"], "1"),
    (["學生票", "活動票"], "1"),
    (["特別場套票", "學生票", "早場優惠票"], "2"),
    (["學生票"], "0"),
    (["特別場套票", "學生票"], "1"),
    (["敬老票", "愛心票"], "0"),
])
def test_full_ticket_falls_back_to_event_ticket_then_first(labels, expected):
    rows = [{"rowId": str(i), "label": label, "quantity": 0} for i, label in enumerate(labels)]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full")["rowId"] == expected


def test_named_ticket_type_never_falls_back():
    rows = [{"rowId": "0", "label": "全票", "quantity": 0}]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="鑰匙圈套票") is None


@pytest.mark.parametrize("labels,expected", [
    (["$750 《蜘蛛人：重生日》紐約天際線場套票 電影票 ✕ 1、特典兌換券 ✕ 1"], "0"),
    (["吉伊卡哇鑰匙圈套票", "吉伊卡哇單人套票"], "0"),
    (["全票+爆米花套餐"], "0"),
])
def test_bundle_only_screening_uses_the_first_bundle(labels, expected):
    rows = [{"rowId": str(i), "identity": label, "quantity": 0} for i, label in enumerate(labels)]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full")["rowId"] == expected


def test_full_ticket_skips_bundle_even_when_listed_first():
    rows = [
        {"rowId": "0", "identity": "全票套票（含鑰匙圈）", "quantity": 0},
        {"rowId": "1", "identity": "全票 NT$330", "quantity": 0},
        {"rowId": "2", "identity": "學生票 NT$290", "quantity": 0},
    ]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full")["rowId"] == "1"


def test_student_ticket_picks_student_row():
    rows = [{"rowId": "0", "identity": "全票", "quantity": 0},
            {"rowId": "1", "identity": "學生票", "quantity": 0}]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="student")["rowId"] == "1"


def test_named_bundle_is_an_explicit_opt_in():
    rows = [{"rowId": "0", "identity": "全票", "quantity": 0},
            {"rowId": "1", "identity": "吉伊卡哇鑰匙圈套票", "quantity": 0}]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="鑰匙圈套票")["rowId"] == "1"


def _bot(ticket_count=2):
    return ShowtimesTakeoverFlow(AppConfig(), EventConfig(
        name="test", platform="showtimes", url="", ticket_count=ticket_count))


@pytest.mark.asyncio
async def test_no_matching_ticket_stops_and_warns_without_clicking(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot()
    bot.config.showtimes.ticket_type = "鑰匙圈套票"  # named product: no fallback
    warnings = []
    bot._warning_callback = warnings.append
    rows = [{"rowId": "0", "identity": "學生票", "label": "學生票 - 0 +", "quantity": 0}]

    async def fake_evaluate(expr):
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": [], "active": ""}
        if expr == flow.READ_TICKET_ROWS_JS:
            return rows
        pytest.fail("Must not click a different ticket type")
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is False
    assert not bot._stop_requested  # first sighting only re-checks (page may still render)
    bot._ticket_row_missing_since -= flow._TICKET_ROW_MISSING_GRACE_SECONDS + 1
    assert await bot._set_ticket_quantity() is False
    assert bot._stop_requested
    assert len(warnings) == 1 and "學生票" in warnings[0]


@pytest.mark.asyncio
async def test_bundle_only_screening_buys_exactly_that_bundle(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot(ticket_count=2)
    name = "$750 《蜘蛛人：重生日》紐約天際線場套票 電影票 ✕ 1"
    state = {"qty": 0}
    reports = []
    bot._status_callback = reports.append

    async def fake_evaluate(expr):
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": [], "active": ""}
        if expr == flow.READ_TICKET_ROWS_JS:
            return [{"rowId": "0", "identity": name, "quantity": state["qty"]}]
        assert expr == flow._set_ticket_quantity_js(0, 2, name)
        state["qty"] += 1
        return {"changed": True, "quantity": state["qty"]}
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is False  # first bundle-only view: settle
    assert state["qty"] == 0
    bot._bundle_only_since -= flow._BUNDLE_FALLBACK_SETTLE_SECONDS + 0.01
    assert await bot._set_ticket_quantity() is True
    assert state["qty"] == 2
    assert not bot._stop_requested
    assert any("改選套票" in r for r in reports)


@pytest.mark.asyncio
async def test_two_bundles_never_both_selected(monkeypatch):
    """Regression: keychain bundle 1 + single bundle 1 instead of 2 of one bundle."""
    from ticket_bot.showtimes_takeover import flow
    bot = _bot(ticket_count=2)
    state = {"鑰匙圈套票": 0, "單人套票": 1}
    calls = []

    async def fake_evaluate(expr):
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": [], "active": ""}
        if expr == flow.READ_TICKET_ROWS_JS:
            return [{"rowId": "0", "identity": "鑰匙圈套票", "quantity": state["鑰匙圈套票"]},
                    {"rowId": "1", "identity": "單人套票", "quantity": state["單人套票"]}]
        if expr == flow._set_ticket_quantity_js(1, 0, "單人套票"):
            calls.append("clear")
            state["單人套票"] = 0
            return {"changed": True, "quantity": 0}
        if expr == flow._set_ticket_quantity_js(0, 2, "鑰匙圈套票"):
            calls.append("set")
            state["鑰匙圈套票"] += 1
            return {"changed": True, "quantity": state["鑰匙圈套票"]}
        pytest.fail(f"Unexpected page operation: {expr[:80]}")
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is False
    bot._bundle_only_since -= flow._BUNDLE_FALLBACK_SETTLE_SECONDS + 0.01
    assert await bot._set_ticket_quantity() is True
    assert state == {"鑰匙圈套票": 2, "單人套票": 0}
    assert calls[0] == "clear"


def test_identity_keeps_price_digits():
    rows = _read_rows("addCard('$750 紐約天際線場套票 電影票 ✕ 1');")
    assert rows[0]["identity"] == "$750 紐約天際線場套票 電影票 ✕ 1"


@pytest.mark.asyncio
async def test_late_rendered_movie_ticket_is_still_used(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot(ticket_count=1)
    pages = iter([
        [{"rowId": "0", "identity": "特別場套票", "quantity": 0}],
        [{"rowId": "0", "identity": "特別場套票", "quantity": 0},
         {"rowId": "1", "identity": "全票", "quantity": 0}],
        [{"rowId": "0", "identity": "特別場套票", "quantity": 0},
         {"rowId": "1", "identity": "全票", "quantity": 1}],
    ])

    async def fake_evaluate(expr):
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": [], "active": ""}
        if expr == flow.READ_TICKET_ROWS_JS:
            return next(pages)
        assert expr == flow._set_ticket_quantity_js(1, 1, "全票")
        return {"changed": True, "reason": "ready", "quantity": 1}
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is False
    assert await bot._set_ticket_quantity() is True
    assert not bot._stop_requested


@pytest.mark.asyncio
async def test_preselected_bundle_is_cleared_before_movie_ticket(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot(ticket_count=2)
    state = {"套票": 1, "全票": 0}
    calls = []

    def rows():
        return [{"rowId": "0", "identity": "特別場套票", "quantity": state["套票"]},
                {"rowId": "1", "identity": "全票", "quantity": state["全票"]}]

    async def fake_evaluate(expr):
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": [], "active": ""}
        if expr == flow.READ_TICKET_ROWS_JS:
            return rows()
        if expr == flow._set_ticket_quantity_js(0, 0, "特別場套票"):
            calls.append("clear-bundle")
            state["套票"] = 0
            return {"changed": True, "reason": "ready", "quantity": 0}
        if expr == flow._set_ticket_quantity_js(1, 2, "全票"):
            calls.append("set-ticket")
            state["全票"] += 1
            return {"changed": True, "quantity": state["全票"]}
        pytest.fail(f"Unexpected page operation: {expr[:80]}")
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is True
    assert calls == ["clear-bundle", "set-ticket", "set-ticket"]
    assert state == {"套票": 0, "全票": 2}


@pytest.mark.asyncio
async def test_submission_blocked_if_other_product_reappears(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot(ticket_count=1)
    pages = iter([
        [{"rowId": "0", "identity": "全票", "quantity": 1},
         {"rowId": "1", "identity": "特別場套票", "quantity": 0}],
        [{"rowId": "0", "identity": "全票", "quantity": 1},
         {"rowId": "1", "identity": "特別場套票", "quantity": 1}],
    ])

    async def fake_evaluate(expr):
        if expr == flow.READ_TICKET_TABS_JS:
            return {"tabs": [], "active": ""}
        if expr == flow.READ_TICKET_ROWS_JS:
            return next(pages)
        pytest.fail("No click expected: target already at count")
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._set_ticket_quantity() is False


# --- Concessions skip on the real ShowTimes layout ---------------------------

CONCESSIONS_PAGE = "location.pathname='/ticketing/cart/selectConcessions';"


def test_concessions_live_layout_skips_with_confirm_order():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(CONCESSIONS_PAGE + "addCard('$360 小小兵復古攝影機膠捲杯');addCard('$149 BOB導演購物袋');"
                     "nodes.push(node('已選 0 項餐點'),node('確認訂單'));", flow.SKIP_CONCESSIONS_JS)
    assert result["clicks"] == ["確認訂單"]


def test_concessions_cart_summary_alone_is_zero_evidence():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(CONCESSIONS_PAGE + "nodes.push(node('已選 0 項餐點'),node('確認訂單'));",
                     flow.SKIP_CONCESSIONS_JS)
    assert result["clicks"] == ["確認訂單"]


def test_concessions_cart_summary_nonzero_blocks_skip():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(CONCESSIONS_PAGE + "addCard('$360 杯');nodes.push(node('已選 1 項餐點'),node('確認訂單'));",
                     flow.SKIP_CONCESSIONS_JS)
    assert result["clicks"] == []
    assert result["results"][0]["reason"] == "concessions-not-empty"


def test_concessions_before_render_reports_not_ready():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(CONCESSIONS_PAGE, flow.SKIP_CONCESSIONS_JS)
    assert result["clicks"] == []
    assert result["results"][0]["reason"] == "skip-not-ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["skip-not-ready", "concessions-loading", "concessions-unverified",
                                    "concession-dialog"])
async def test_concessions_waits_for_render_before_giving_up(monkeypatch, reason):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot()
    warnings = []
    bot._warning_callback = warnings.append

    async def fake_evaluate(expr):
        if expr == flow.DISMISS_SEAT_NOT_RESERVED_JS:
            assert reason == "concession-dialog"  # only checked when a dialog blocks the page
            return None                            # some other dialog: not the seat error
        assert expr == flow.SKIP_CONCESSIONS_JS
        return {"clicked": False, "reason": reason}
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._click_next_button("concessions") is False
    assert await bot._click_next_button("concessions") is False
    assert not bot._stop_requested and not warnings
    bot._concessions_wait_since -= flow._CONCESSIONS_SETTLE_SECONDS + 0.1
    assert await bot._click_next_button("concessions") is False
    assert bot._stop_requested and len(warnings) == 1


@pytest.mark.asyncio
async def test_concessions_skip_succeeds_after_page_renders(monkeypatch):
    bot = _bot()
    replies = iter([{"clicked": False, "reason": "skip-not-ready"},
                    {"clicked": True, "label": "確認訂單"}])

    async def fake_evaluate(expr):
        return next(replies)
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._click_next_button("concessions") is False
    assert await bot._click_next_button("concessions") is True
    assert not bot._stop_requested


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["concessions-not-empty", "ambiguous-skip"])
async def test_concessions_real_selection_stops_immediately(monkeypatch, reason):
    bot = _bot()

    async def fake_evaluate(expr):
        return {"clicked": False, "reason": reason}
    monkeypatch.setattr(bot.cdp, "evaluate", fake_evaluate)

    assert await bot._click_next_button("concessions") is False
    assert bot._stop_requested


def test_identity_ignores_selected_badge():
    rows = _read_rows("addCard('✕ 2 $750 紐約天際線場套票 電影票 ✕ 1');")
    assert rows[0]["identity"] == "$750 紐約天際線場套票 電影票 ✕ 1"
    assert ShowtimesTakeoverFlow._row_identity({"identity": "✕ 1 $750 套票"}) == "$750 套票"


@pytest.mark.asyncio
async def test_url_fallback_rearms_after_leaving_verified_seat_page(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    monkeypatch.setenv("SHOWTIMES_SEAT_URL_FALLBACK", "1")
    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(name="test", platform="showtimes", url="", ticket_count=1))
    assert bot._seat_url_fallback_enabled
    url = "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123"
    context = {"heading":"電影", "session":"10/2819:00", "venue":"秀泰影城"}
    bot._ticket_submission_url = url
    bot._ticket_submission_context = dict(context)
    async def evaluate(script):
        if script == flow.READ_SEAT_MAP_JS:
            return {"routeOk":True,"mapReady":True,"requiredFromPage":1}
        if script == flow.READ_FALLBACK_CONTEXT_JS:
            return dict(context)
        return {"scheduled":True}
    monkeypatch.setattr(bot.cdp,"evaluate",evaluate)
    assert await bot._try_seat_url_fallback(url,"retry-ticket") is True
    assert await bot._check_seat_url_arrival("select_seats") is False
    assert bot._seat_url_verified and not bot._stop_requested
    # Staying on / reloading the seat page must not re-arm.
    assert bot._rearm_seat_url_fallback("select_seats") is False
    assert bot._rearm_seat_url_fallback("select_ticket_types") is True
    # A stale rejection without a fresh submission must not jump.
    assert await bot._try_seat_url_fallback(url,"retry-ticket") is False
    bot._ticket_submission_url = url
    bot._ticket_submission_context = dict(context)
    assert await bot._try_seat_url_fallback(url,"retry-ticket") is True


def test_url_fallback_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SHOWTIMES_SEAT_URL_FALLBACK")
    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(name="test", platform="showtimes", url="", ticket_count=1))
    assert not bot._seat_url_fallback_enabled


@pytest.mark.parametrize("position,expected", [(0, "0"), (1, "0"), (2, "1"), (3, "2"), (9, "0")])
def test_fallback_position_picks_that_row_or_auto(position, expected):
    labels = ["$1,600 連映場", "$800 愛心連映場", "連映場套票"]
    rows = [{"rowId": str(i), "label": label, "quantity": 0} for i, label in enumerate(labels)]
    picked = ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full", fallback_position=position)
    assert picked["rowId"] == expected


def test_fallback_position_ignored_when_asked_type_exists():
    rows = [{"rowId": "0", "label": "學生票", "quantity": 0}, {"rowId": "1", "label": "全票", "quantity": 0}]
    assert ShowtimesTakeoverFlow._pick_ticket_row(rows, ticket_type="full", fallback_position=1)["rowId"] == "1"


@pytest.mark.asyncio
async def test_seat_not_reserved_on_addon_page_goes_back_to_seats(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = _bot(ticket_count=1)
    bot._seat_attempted_keys = {"F-12"}
    calls, reports = [], []
    bot._status_callback = reports.append

    async def evaluate(script):
        calls.append(script)
        if script == flow.DISMISS_SEAT_NOT_RESERVED_JS:
            return {"dismissed": True, "message": "座位尚未保留成功，請重新選位"}
        return {"scheduled": True}

    async def no_wait(_):
        pass
    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    monkeypatch.setattr(flow.asyncio, "sleep", no_wait)
    assert await bot._recover_seat_not_reserved() is True
    assert calls == [flow.DISMISS_SEAT_NOT_RESERVED_JS, flow.RETURN_TO_SEATS_JS]
    assert bot._seat_rejected_keys == {"F-12"} and not bot._stop_requested


@pytest.mark.asyncio
async def test_addon_page_without_that_dialog_is_left_alone(monkeypatch):
    bot = _bot()

    async def evaluate(_script):
        return None
    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    assert await bot._recover_seat_not_reserved() is False


def test_url_fallback_follows_panel_switch(monkeypatch):
    monkeypatch.delenv("SHOWTIMES_SEAT_URL_FALLBACK")
    event = EventConfig(name="test", platform="showtimes", url="", ticket_count=1)
    assert AppConfig().showtimes.seat_url_fallback is False
    cfg = AppConfig()
    cfg.showtimes.seat_url_fallback = True
    assert ShowtimesTakeoverFlow(cfg, event)._seat_url_fallback_enabled
    assert not ShowtimesTakeoverFlow(AppConfig(), event)._seat_url_fallback_enabled
