"""Offline discovery regressions: no CDP connection or real website requests."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from ticket_bot.miramar_takeover import dom, flow as flow_module
from ticket_bot.miramar_takeover.flow import discover_target
from ticket_bot.miramar_takeover.models import MiramarConfig, movie_matches, showtime_matches
from .test_miramar_flow import TARGET_URL, confirmation, payment, seats, setup_flow, tickets


def config(**changes):
    return MiramarConfig(target_mode="discover", movie_name="測試直播場", show_date="2026-10-25",
                         show_time="14:45", sale_time="2026-09-29T12:00:00+08:00", **changes)


def timetable(*showtimes):
    return {"state": "timetable", "showtimes": list(showtimes)}


def showtime(**changes):
    return {"movie": "測試直播場", "date": "10/25日", "time": "14:45", "url": TARGET_URL, **changes}


def setup_discovery(monkeypatch, snapshots, *, at="2026-09-29T12:00:00+08:00", **changes):
    values = {"target_mode": "discover", "movie_name": "測試直播場", "show_date": "2026-10-25",
              "show_time": "14:45", "sale_time": "2026-09-29T12:00:00+08:00", **changes}
    bot, engine, reports, clock, connections = setup_flow(monkeypatch, snapshots, **values)

    class ClockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(at) + timedelta(seconds=clock.now)

    monkeypatch.setattr(flow_module, "datetime", ClockDateTime)
    return bot, engine, reports, clock, connections


def test_default_url_mode_accepts_empty_discovery_metadata():
    value = MiramarConfig(target_url=TARGET_URL)
    assert value.target_mode == "url"
    assert value.movie_name == value.show_date == value.show_time == ""
    assert MiramarConfig.from_dict(value.to_dict()) == value


def test_discovery_clears_stale_saved_url_and_round_trips():
    value = config(target_url=TARGET_URL)
    assert value.target_url == ""
    assert MiramarConfig.from_dict(value.to_dict()) == value


@pytest.mark.parametrize("changes", [
    {"target_mode": "any"}, {"movie_name": " "}, {"show_date": "10/25"},
    {"show_date": "2026-02-30"}, {"show_date": "2026-1-25"},
    {"show_time": "2:45"}, {"show_time": "24:00"}, {"show_time": "14:60"},
    {"sale_time": ""}, {"sale_time": "2026-09-29"}, {"sale_time": "2026-10-26T12:00"},
    {"sale_time": "2026-10-25T14:46"}, {"sale_time": "2026-01-01T00:00"},
    {"movie_name": None}, {"show_date": None}, {"show_time": None},
])
def test_discovery_requires_complete_unambiguous_settings(changes):
    raw = config().to_dict()
    raw.update(changes)
    with pytest.raises(ValueError):
        MiramarConfig.from_dict(raw)


@pytest.mark.parametrize("observed,requested,expected", [
    ("測試直播場", "測試直播場", True),
    (" 測試直播場\nSample Live Show ", "測試直播場", True),
    ("測試直播場 SAMPLE 2: LIVE", "測試直播場", True),
    ("Ｓａｍｐｌｅ　Ｆｉｌｍ", "sample film", True),
    ("Sample Film 2", "Sample Film", False),
    ("新測試直播場", "測試直播場", False),
    ("測試直播場第二集", "測試直播場", False),
    ("測試直播場 2 Sample", "測試直播場", False),
    ("測試直播場 Special 特別場", "測試直播場", False),
    ("測試直播場 Sample", "測試直播場 Sample Two", False),
    ("測試直播場Sample", "測試直播場", False),
    ("測試直播場 日本語", "測試直播場", False),
])
def test_title_matching_never_uses_arbitrary_substrings(observed, requested, expected):
    assert movie_matches(observed, requested) is expected


@pytest.mark.parametrize("display", [
    "2026/10/25", "2026-10-25", "2026年10月25日", "10/25日", "10/25(日)",
    "10/25（日）", "10月25日", "10/25 星期日", "10/25 週日", "10/25 周天",
])
def test_visible_date_formats(display):
    assert showtime_matches(showtime(date=display), config(), date(2026, 9, 29))


@pytest.mark.parametrize("changes", [
    {"date": "2025/10/25"}, {"date": "10/25六"}, {"date": "10/26"},
    {"date": "10/32"}, {"date": "2026/10/25 2027/10/25"},
    {"time": "14:450"}, {"time": "14:45 / 18:30"}, {"time": "15:45"},
])
def test_date_time_mismatches_rejected(changes):
    assert not showtime_matches(showtime(**changes), config(), date(2026, 9, 29))


def test_yearless_date_requires_sale_and_current_date_window():
    value = MiramarConfig(target_mode="discover", movie_name="跨年場", show_date="2027-01-02",
                          show_time="09:05", sale_time="2026-12-28T12:00")
    item = showtime(movie="跨年場", date="1/2六", time="9:05")
    assert showtime_matches(item, value, date(2026, 12, 28))
    assert not showtime_matches(item, value, date(2025, 12, 28))
    assert not showtime_matches(item, value, date(2027, 1, 3))


def test_discovery_deduplicates_canonical_identity_and_ignores_invalid_links(monkeypatch):
    setup_discovery(monkeypatch, [])
    reordered = TARGET_URL.split("?")[0].lower() + "?session=437203&id=EE9DBEFB-9630-43CB-9DD3-545306006663"
    assert discover_target([
        showtime(), showtime(url=reordered), showtime(url="https://evil.test/Booking/TicketType"),
        showtime(url=TARGET_URL + "&session=9"), showtime(movie="其他電影"),
    ], config()) == TARGET_URL


@pytest.mark.parametrize("url", [
    TARGET_URL.replace("437203", "437204"),
    TARGET_URL.replace("ee9dbefb", "ae9dbefb"),
])
def test_multiple_unique_sessions_are_ambiguous(monkeypatch, url):
    setup_discovery(monkeypatch, [])
    with pytest.raises(ValueError, match="多個不同場次"):
        discover_target([showtime(), showtime(url=url)], config())


@pytest.mark.asyncio
async def test_waits_sale_then_refreshes_before_discovering(monkeypatch):
    bot, engine, reports, clock, connections = setup_discovery(monkeypatch, [
        timetable(showtime()), timetable(showtime()), tickets(), tickets(1), seats(),
        seats(selected=(12,)), confirmation(), payment(),
    ], at="2026-09-29T11:59:58+08:00")
    original_pause = bot._pause

    async def pause(seconds):
        if clock.now < 2:
            assert not connections and not engine.actions and not engine.read_count
        await original_pause(seconds)

    bot._pause = pause
    result = await bot.run()
    assert result["status"] == "awaiting_payment"
    assert result["details"]["target_url"] == bot.resolved_target_url == TARGET_URL
    assert bot.config.target_url == ""
    assert engine.actions[0] == ("reload", {"expected": {}, "stage": "timetable", "identity": {}})
    assert engine.actions[1] == ("navigate", {"url": TARGET_URL})
    assert [kind for kind, _ in engine.actions].count("confirmation") == 1
    assert reports[0]["status"] == "waiting_sale"
    assert any(report["status"] == "target_locked" for report in reports)
    assert engine.closed


@pytest.mark.asyncio
async def test_empty_list_waits_and_reloads_until_target_appears(monkeypatch):
    bot, engine, reports, clock, _ = setup_discovery(monkeypatch, [
        timetable(), timetable(), timetable(showtime()), tickets(), tickets(1), seats(),
        seats(selected=(12,)), confirmation(), payment(),
    ])
    assert (await bot.run())["status"] == "awaiting_payment"
    assert [kind for kind, _ in engine.actions[:3]] == ["reload", "reload", "navigate"]
    assert clock.now >= bot.config.wait_seconds + 2
    assert any(report["status"] == "waiting_target" for report in reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [tickets(), seats(), confirmation(), payment(), {"state": "payment_redirect"}])
async def test_discovery_never_adopts_existing_booking(monkeypatch, page):
    bot, engine, _, _, _ = setup_discovery(monkeypatch, [page])
    result = await bot.run()
    assert result["status"] == "needs_attention"
    assert "官方場次列表" in result["message"]
    assert not engine.actions and not bot.identity and not bot.resolved_target_url


@pytest.mark.asyncio
async def test_ambiguous_match_stops_without_navigation(monkeypatch):
    bot, engine, _, _, _ = setup_discovery(monkeypatch, [
        timetable(), timetable(showtime(), showtime(url=TARGET_URL.replace("437203", "437204"))),
    ])
    result = await bot.run()
    assert result["status"] == "needs_attention" and "多個不同場次" in result["message"]
    assert [kind for kind, _ in engine.actions] == ["reload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"movie": "測試直播場第二集"}, {"date": "2026/10/26"}, {"time": "18:00"},
    {"url": TARGET_URL.replace("437203", "437204")},
])
async def test_ticket_page_rechecks_requested_showtime_before_selecting(monkeypatch, changes):
    bot, engine, _, _, _ = setup_discovery(monkeypatch, [
        timetable(), timetable(showtime()), tickets(**changes),
    ])
    assert (await bot.run())["status"] == "needs_attention"
    assert [kind for kind, _ in engine.actions] == ["reload", "navigate"]


@pytest.mark.asyncio
async def test_stop_while_waiting_for_target_does_not_reload_again(monkeypatch):
    bot, engine, reports, _, _ = setup_discovery(monkeypatch, [timetable(), timetable()])
    original_pause = bot._pause

    async def pause(seconds):
        await original_pause(seconds)
        if seconds == bot.config.wait_seconds:
            bot.request_stop()

    bot._pause = pause
    assert (await bot.run())["status"] == "stopped"
    assert [kind for kind, _ in engine.actions] == ["reload"]
    assert reports[-1]["status"] == "stopped"


@pytest.mark.asyncio
async def test_expired_yearless_target_stops_before_refresh(monkeypatch):
    bot, engine, _, _, _ = setup_discovery(monkeypatch, [timetable(showtime())], at="2027-09-29T12:00:00+08:00")
    assert (await bot.run())["status"] == "needs_attention"
    assert not engine.actions


def run_js(script, *, links=(), path="/Timetable/Index"):
    node = shutil.which("node") or str(Path("C:/Program Files/nodejs/node.exe"))
    if not Path(node).is_file():
        pytest.skip("Node unavailable for offline DOM script regression")
    setup = """
const location={origin:'https://www.miramarcinemas.tw',pathname:PATH,assign:url=>{assigned=url;}};
let assigned='';
const title={innerText:'測試直播場\\nSample Live Show',textContent:'測試直播場Sample Live Show'};
const date={id:'booking_10月25日',textContent:'10/25日'};
const group={querySelector:()=>title,querySelectorAll:()=>[date]};
const links=LINKS.map(href=>({href,textContent:'14:45',closest:sel=>sel==='.timetable_list'?group:{classList:['block','10月25日']}}));
const document={readyState:'complete',querySelectorAll:sel=>sel==='a[href]'?links:[]};
const value=eval(SCRIPT);
process.stdout.write(JSON.stringify({value,assigned}));
""".replace("PATH", json.dumps(path)).replace("LINKS", json.dumps(links)).replace("SCRIPT", json.dumps(script))
    completed = subprocess.run([node, "-e", setup], capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(completed.stdout)


def test_dom_recognizes_timetable_before_any_booking_links_exist():
    result = run_js(dom.READ_STATE_JS)
    assert result["value"]["state"] == "timetable"
    assert result["value"]["showtimes"] == []


def test_dom_preserves_bilingual_title_boundary():
    result = run_js(dom.READ_STATE_JS, links=[TARGET_URL])
    assert result["value"]["showtimes"] == [showtime(movie="測試直播場 Sample Live Show")]


@pytest.mark.parametrize("url,accepted", [
    (TARGET_URL, True),
    (TARGET_URL.split("?")[0] + "?session=437203&id=EE9DBEFB-9630-43CB-9DD3-545306006663", True),
    (TARGET_URL.replace("437203", "437204"), False),
    (TARGET_URL + "&session=437203", False),
    (TARGET_URL + "&next=payment", False),
    (TARGET_URL + "#confirmation", False),
    (TARGET_URL.replace("www.miramarcinemas.tw", "evil.test"), False),
])
def test_navigation_rechecks_canonical_link_without_following_other_targets(url, accepted):
    result = run_js(dom.navigate_script(TARGET_URL), links=[url])
    assert result["value"] is accepted
    assert result["assigned"] == (TARGET_URL if accepted else "")
