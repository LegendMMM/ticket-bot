"""Movie-ticket-only guards: never substitute concessions for an unavailable fare."""
import json
import shutil
import subprocess

import pytest

from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.showtimes_takeover.flow import ShowtimesTakeoverFlow


@pytest.mark.parametrize("label", ["爆米花", "全票套餐", "全票＋飲料", "特別場套票", "學生票", "加購商品"])
def test_full_ticket_never_falls_back_to_another_product(label):
    assert ShowtimesTakeoverFlow._pick_ticket_row(
        [{"rowId": "0", "label": label, "quantity": 0}], "full"
    ) is None


@pytest.mark.asyncio
async def test_existing_extra_product_blocks_submission(monkeypatch):
    from ticket_bot.showtimes_takeover import flow
    bot = ShowtimesTakeoverFlow(AppConfig(), EventConfig(
        name="test", platform="showtimes", url="https://www.showtimes.com.tw/ticketing", ticket_count=1,
    ))
    async def read_only(expr):
        assert expr == flow.READ_TICKET_ROWS_JS
        return [
            {"rowId": "0", "label": "全票", "quantity": 1},
            {"rowId": "1", "label": "加購套餐", "quantity": 1},
        ]
    monkeypatch.setattr(bot.cdp, "evaluate", read_only)
    assert await bot._set_ticket_quantity() is False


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


def test_row_index_matches_click_list_even_when_first_container_is_hidden():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom("addCard('加購套餐',0,true);addCard('全票');",
                     flow.READ_TICKET_ROWS_JS, flow._set_ticket_quantity_js(1, 1, "全票"))
    assert result["results"][0][0]["rowId"] == "1"
    assert result["clicks"] == ["全票"]
    assert result["quantities"] == [0, 1]


def test_reordered_product_does_not_get_clicked():
    from ticket_bot.showtimes_takeover import flow
    result = run_dom("addCard('加購套餐');addCard('全票');", flow._set_ticket_quantity_js(0, 1, "全票"))
    assert result["clicks"] == []


@pytest.mark.parametrize("route", ["/ticketing/cart/selectSeats", "/ticketing/cart/confirmOrder"])
def test_quantity_never_touches_other_routes(route):
    from ticket_bot.showtimes_takeover import flow
    result = run_dom(f"addCard('全票');location.pathname={json.dumps(route)};",
                     flow._set_ticket_quantity_js(0, 1, "全票"))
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
