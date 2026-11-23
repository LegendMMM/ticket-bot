"""Per-step timing knobs: bounds, plumbing, and the flow paths that use them."""
from __future__ import annotations

import pytest

import ticket_bot.vieshow_takeover_v3.flow as flow_module
from ticket_bot.config import AppConfig, EventConfig
from ticket_bot.vieshow_takeover_v3.flow import VieShowTakeoverV3
from ticket_bot.vieshow_takeover_v3.timing import KNOBS, VieShowTiming, clamp, timing_from_settings
from ticket_bot.web import app as app_module
from ticket_bot.web.runtime import build_runtime_objects


def _bot(timing: VieShowTiming | None = None) -> VieShowTakeoverV3:
    return VieShowTakeoverV3(AppConfig(), EventConfig(name="t", platform="vieshow", url="x"), timing=timing)


def test_defaults_match_the_dataclass():
    defaults = VieShowTiming()
    for knob in KNOBS:
        assert getattr(defaults, knob.key) == knob.default
        assert knob.minimum <= knob.default <= knob.maximum


def test_values_are_clamped_so_a_typo_cannot_flood_requests():
    assert clamp("showtime_retry", 0) == 0.5
    assert clamp("presale_refresh", "0.1") == 1.0
    assert clamp("seat_refresh", 999) == 30.0
    assert clamp("rules_retry", "abc") == 0.1
    assert clamp("continue_no_nav", float("nan")) == 0.6


def test_timing_from_settings_reads_prefixed_keys_and_blank_means_default():
    timing = timing_from_settings({"timing_showtime_retry": "0.7", "timing_presale_refresh": "", "ticket_count": 2})
    assert timing.showtime_retry == 0.7
    assert timing.presale_refresh == 5.0
    assert timing.changed() == {"showtime_retry": 0.7}


def test_site_error_backoff_doubles_up_to_thirty_seconds():
    timing = VieShowTiming(site_error_backoff=4.0)
    assert [timing.site_error_delay(n) for n in range(5)] == [4.0, 8.0, 16.0, 30.0, 30.0]
    assert VieShowTiming(site_error_backoff=45.0).site_error_delay(3) == 45.0


def test_runtime_spec_carries_timing_from_the_console():
    spec = build_runtime_objects({"mode": "takeover", "takeover": True, "ticket_count": 1,
                                  "timing_continue_no_nav": "0.4"})
    assert spec.timing.continue_no_nav == 0.4


def test_console_saves_timing_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_is_local_port_open", lambda port: False)
    client = app_module.create_app(str(tmp_path / "config.yaml")).test_client()
    client.put("/api/settings", json={"settings": {"timing_seat_refresh": "0.8"}})
    assert client.get("/api/settings").get_json()["settings"]["timing_seat_refresh"] == "0.8"
    page = client.get("/").get_data(as_text=True)
    assert all(f'id="timing_{knob.key}"' in page for knob in KNOBS)


@pytest.mark.asyncio
async def test_rules_step_never_presses_continue_on_an_unticked_box(monkeypatch):
    bot = _bot(VieShowTiming(rules_retry=0.25))
    events: list[str] = []

    async def agree():
        events.append("agree")
        return False

    async def press():
        events.append("continue")
        return True

    async def fake_sleep(seconds):
        events.append(f"sleep:{seconds}")

    monkeypatch.setattr(bot, "_click_rules_agree", agree)
    monkeypatch.setattr(bot, "_click_rules_continue", press)
    monkeypatch.setattr(flow_module.asyncio, "sleep", fake_sleep)
    assert await bot._agree_rules_then_continue() is False
    assert events == ["agree", "sleep:0.25"]


@pytest.mark.asyncio
async def test_navigation_state_detects_new_document_unloading_and_idle(monkeypatch):
    bot = _bot()
    replies = iter([
        {"token": "vs9", "nav": False, "busy": False, "ready": "complete"},
        {"token": "vs1", "nav": True, "busy": False, "ready": "complete"},
        {"token": "vs1", "nav": False, "busy": True, "ready": "complete"},
        {"token": "vs1", "nav": False, "busy": False, "ready": "complete"},
    ])

    async def evaluate(_expr):
        return next(replies)

    monkeypatch.setattr(bot.cdp, "evaluate", evaluate)
    assert [await bot._navigation_state("vs1") for _ in range(4)] == ["new", "busy", "busy", "idle"]

    async def broken(_expr):
        raise RuntimeError("Execution context was destroyed")

    monkeypatch.setattr(bot.cdp, "evaluate", broken)
    assert await bot._navigation_state("vs1") == "busy"


@pytest.mark.asyncio
async def test_each_page_change_logs_how_long_the_step_took(monkeypatch):
    bot = _bot()
    reports: list[str] = []
    bot.set_status_callback(reports.append)
    clock = [10.0]

    class FakeLoop:
        def time(self):
            return clock[0]

    monkeypatch.setattr(flow_module.asyncio, "get_running_loop", lambda: FakeLoop())
    bot._first_click_at = 10.0  # noqa: SLF001
    bot._report_step_time("", "ticket_showtime")
    clock[0] = 10.84
    bot._report_step_time("ticket_showtime", "booking_rules")
    clock[0] = 13.0
    bot._report_step_time("booking_rules", "order_confirm")
    assert reports == ["⏱ 場次 → 訂票規定：0.84 秒", "⏱ 訂票規定 → 付款頁：2.16 秒", "⏱ 從點場次到付款頁共 3.00 秒"]
