from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
from types import SimpleNamespace

import pytest

from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.miramar_takeover import coordination, flow as flow_module
from ticket_bot.miramar_takeover.coordination import SeatCoordinator
from ticket_bot.miramar_takeover.flow import MiramarFlow, connect_browser, inspect_browser, select_target
from ticket_bot.miramar_takeover.models import CDP_URL, MiramarConfig, ticket_identity

from .test_miramar_flow import TARGET_URL, FakeEngine, confirmation, payment, seats, tickets


IDENTITY = ticket_identity(TARGET_URL)


def target(port=9444):
    return {
        "type": "page", "id": "miramar", "url": TARGET_URL,
        "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/miramar",
    }


@pytest.mark.parametrize("port", [9444, 19444, 19445, 19543])
def test_only_requested_managed_port_is_selected(port):
    endpoint = f"http://127.0.0.1:{port}"
    assert select_target([target(port)], endpoint) == target(port)["webSocketDebuggerUrl"]
    other = 19445 if port != 19445 else 19446
    with pytest.raises(ValueError):
        select_target([target(other)], endpoint)


@pytest.mark.parametrize("endpoint", [
    "http://example.com:19444", "http://127.0.0.1.evil.test:19444",
    "http://127.0.0.1:19443", "http://127.0.0.1:19544", "http://127.0.0.1:9222",
    "http://127.0.0.1:9444/path", "http://127.0.0.1:9444?query=1",
    "http://127.0.0.1:9444#fragment", "http://user@127.0.0.1:9444",
    "https://127.0.0.1:19444", "ws://127.0.0.1:19444", "http://127.0.0.1",
])
def test_invalid_cdp_endpoints_fail_before_connection(endpoint):
    with pytest.raises(ValueError):
        MiramarFlow(MiramarConfig(target_url=TARGET_URL), cdp_url=endpoint)


@pytest.mark.asyncio
async def test_connect_uses_assigned_discovery_port_and_socket(monkeypatch):
    discovery = []
    connections = []

    def discover(url):
        discovery.append(url)
        return [target(19450)]

    async def connect(ws):
        connections.append(ws)

    monkeypatch.setattr(flow_module, "_http_get_json", discover)
    await connect_browser(SimpleNamespace(connect=connect), "http://localhost:19450/")
    assert discovery == ["http://127.0.0.1:19450/json"]
    assert connections == ["ws://127.0.0.1:19450/devtools/page/miramar"]


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [9444, 19460])
async def test_inspect_preserves_default_signature_and_passes_assigned_port(monkeypatch, port):
    engine = FakeEngine([{"state": "tickets"}])
    calls = []

    async def connect(*args):
        calls.append(args)

    monkeypatch.setattr(flow_module, "MiramarCDPEngine", lambda **_: engine)
    monkeypatch.setattr(flow_module, "connect_browser", connect)
    assert await inspect_browser(f"http://127.0.0.1:{port}") == {"state": "tickets"}
    assert calls == [(engine,)] if port == 9444 else calls == [(engine, "http://127.0.0.1:19460")]
    assert engine.closed


def test_claim_entire_group_atomically_and_scope_by_movie_and_session():
    coordinator = SeatCoordinator()
    assert coordinator.claim("one", IDENTITY, ["1:G:12"])
    assert not coordinator.claim("two", IDENTITY, ["1:G:11", "1:G:12"])
    assert coordinator.count_for_job("two") == 0
    assert coordinator.claim("three", IDENTITY, ["1:G:11"])
    assert coordinator.claim("two", {**IDENTITY, "session": "437204"}, ["1:G:12"])
    assert coordinator.claim("four", {**IDENTITY, "movie_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}, ["1:G:12"])
    assert coordinator.claimed_by_others(IDENTITY, "three") == {"1:G:12"}


def test_same_job_additions_do_not_erase_uncertain_earlier_claims():
    coordinator = SeatCoordinator()
    assert coordinator.claim("one", IDENTITY, ["1:G:12"])
    assert coordinator.claim("one", IDENTITY, ["1:G:13"])
    assert coordinator.claim("one", IDENTITY, ["1:G:12"])
    assert coordinator.count_for_job("one") == 2
    assert coordinator.claimed_by_others(IDENTITY, "two") == {"1:G:12", "1:G:13"}


def test_concurrent_jobs_cannot_claim_overlapping_group():
    coordinator = SeatCoordinator()
    barrier = threading.Barrier(8)

    def claim(index):
        barrier.wait(timeout=5)
        return coordinator.claim(f"job-{index}", IDENTITY, ["1:G:12", "1:G:13"])

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(claim, range(8)))
    assert outcomes.count(True) == 1
    assert sum(coordinator.count_for_job(f"job-{index}") for index in range(8)) == 2


def test_registry_retains_claims_after_restart_until_explicit_release(tmp_path):
    path = tmp_path / "claims.json"
    coordinator = SeatCoordinator(path)
    assert coordinator.claim("one", IDENTITY, ["1:G:12"])
    assert coordinator.claim("two", IDENTITY, ["1:G:13"])
    restored = SeatCoordinator(path)
    assert restored.count_for_job("one") == 1
    assert not restored.claim("other", IDENTITY, ["1:G:12"])
    restored.release("one")
    again = SeatCoordinator(path)
    assert again.count_for_job("one") == 0
    assert again.count_for_job("two") == 1
    assert again.claim("other", IDENTITY, ["1:G:12"])


def test_registry_write_failure_cannot_grant_or_release_claims(tmp_path, monkeypatch):
    path = tmp_path / "claims.json"
    coordinator = SeatCoordinator(path)
    coordinator.claim("one", IDENTITY, ["1:G:12"])

    def fail_replace(*_):
        raise OSError("disk unavailable")

    monkeypatch.setattr(coordination.os, "replace", fail_replace)
    with pytest.raises(OSError):
        coordinator.claim("two", IDENTITY, ["1:G:13"])
    assert coordinator.count_for_job("two") == 0
    with pytest.raises(OSError):
        coordinator.release("one")
    assert coordinator.count_for_job("one") == 1
    assert SeatCoordinator(path).count_for_job("one") == 1


@pytest.mark.parametrize("payload", [
    {}, {"version": 2, "jobs": {}}, {"version": 1, "jobs": {"job": []}},
    {"version": 1, "jobs": {
        "one": [{**IDENTITY, "seats": ["1:G:12"]}],
        "two": [{**IDENTITY, "seats": ["1:G:12"]}],
    }},
])
def test_invalid_registry_fails_closed_without_discarding_file(tmp_path, payload):
    path = tmp_path / "claims.json"
    raw = json.dumps(payload)
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        SeatCoordinator(path)
    assert path.read_text(encoding="utf-8") == raw


def make_flow(monkeypatch, coordinator, job_id, snapshots, *, cdp_url=CDP_URL, **config):
    engine = FakeEngine(snapshots)
    clock = SimpleNamespace(now=0.0)
    clock.time = lambda: clock.now
    monkeypatch.setattr(flow_module, "asyncio", SimpleNamespace(get_running_loop=lambda: clock))
    connections = []

    async def connect(*args):
        connections.append(args)

    monkeypatch.setattr(flow_module, "connect_browser", connect)
    reports = []
    bot = MiramarFlow(
        MiramarConfig(target_url=TARGET_URL, **config), reports.append, engine=engine,
        coordinator=coordinator, job_id=job_id, cdp_url=cdp_url,
    )

    async def pause(seconds):
        clock.now += seconds

    bot._pause = pause
    return bot, engine, reports, connections


def successful_snapshots(number):
    return [
        tickets(), tickets(1), seats(), seats(selected=(number,)),
        confirmation(confirmed_seats=[f"G{number}"]), payment(),
    ]


@pytest.mark.asyncio
async def test_two_jobs_use_distinct_ports_and_cannot_choose_the_same_center_seat(monkeypatch):
    coordinator = SeatCoordinator()
    one, first, _, first_connections = make_flow(
        monkeypatch, coordinator, "one", successful_snapshots(12), cdp_url="http://127.0.0.1:19444",
    )
    assert (await one.run())["status"] == "awaiting_payment"
    two, second, _, second_connections = make_flow(
        monkeypatch, coordinator, "two", successful_snapshots(11), cdp_url="http://127.0.0.1:19445",
    )
    assert (await two.run())["status"] == "awaiting_payment"
    assert [payload["key"] for kind, payload in first.actions if kind == "click_seat"] == ["1:G:12"]
    assert [payload["key"] for kind, payload in second.actions if kind == "click_seat"] == ["1:G:11"]
    assert first_connections == [(first, "http://127.0.0.1:19444")]
    assert second_connections == [(second, "http://127.0.0.1:19445")]
    assert coordinator.count_for_job("one") == coordinator.count_for_job("two") == 1
    assert first.closed and second.closed


@pytest.mark.asyncio
async def test_claim_race_replans_without_clicking_conflict_or_resubmitting_tickets(monkeypatch):
    coordinator = SeatCoordinator()
    original_plan = flow_module.plan_seats
    first_plan = True

    def race_plan(*args, **kwargs):
        nonlocal first_plan
        result = original_plan(*args, **kwargs)
        if first_plan:
            first_plan = False
            assert coordinator.claim("racer", IDENTITY, result)
        return result

    monkeypatch.setattr(flow_module, "plan_seats", race_plan)
    bot, engine, reports, _ = make_flow(monkeypatch, coordinator, "runner", [
        tickets(), tickets(1), seats(), seats(), seats(selected=(11,)),
        confirmation(confirmed_seats=["G11"]), payment(),
    ])
    assert (await bot.run())["status"] == "awaiting_payment"
    assert "waiting_seats" in [report["status"] for report in reports]
    assert [payload["key"] for kind, payload in engine.actions if kind == "click_seat"] == ["1:G:11"]
    assert sum(kind == "next" and payload["stage"] == "tickets" for kind, payload in engine.actions) == 1
    assert sum(kind == "confirmation" for kind, _ in engine.actions) == 1


@pytest.mark.asyncio
async def test_stop_after_claim_but_before_first_click_releases_only_unused_claim(monkeypatch, tmp_path):
    path = tmp_path / "claims.json"
    coordinator = SeatCoordinator(path)
    coordinator.claim("other", IDENTITY, ["1:G:10"])
    bot, engine, _, _ = make_flow(monkeypatch, coordinator, "runner", [tickets(), tickets(1), seats()])
    bot.on_status = lambda result: bot.request_stop() if result["status"] == "selecting_seats" else None
    assert (await bot.run())["status"] == "stopped"
    assert not any(kind == "click_seat" for kind, _ in engine.actions)
    assert coordinator.count_for_job("runner") == 0
    assert coordinator.count_for_job("other") == 1
    assert SeatCoordinator(path).count_for_job("runner") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("click_result", [False, CDPError("unknown click outcome")])
async def test_uncertain_click_preserves_claim_across_restart(monkeypatch, tmp_path, click_result):
    path = tmp_path / "claims.json"
    coordinator = SeatCoordinator(path)
    bot, engine, _, _ = make_flow(monkeypatch, coordinator, "runner", [tickets(), tickets(1), seats()])
    engine.action_results = [True, True, click_result]
    assert (await bot.run())["status"] == "needs_attention"
    assert coordinator.count_for_job("runner") == 1
    assert SeatCoordinator(path).claimed_by_others(IDENTITY, "other") == {"1:G:12"}
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next", "click_seat"]


@pytest.mark.asyncio
async def test_successful_payment_handoff_preserves_persistent_claim(monkeypatch, tmp_path):
    path = tmp_path / "claims.json"
    bot, _, _, _ = make_flow(monkeypatch, SeatCoordinator(path), "runner", successful_snapshots(12))
    assert (await bot.run())["status"] == "awaiting_payment"
    assert SeatCoordinator(path).count_for_job("runner") == 1


@pytest.mark.asyncio
async def test_existing_job_claim_blocks_restart_before_browser_connection(monkeypatch):
    coordinator = SeatCoordinator()
    coordinator.claim("runner", IDENTITY, ["1:G:12"])
    bot, engine, _, connections = make_flow(monkeypatch, coordinator, "runner", [tickets()])
    assert (await bot.run())["status"] == "needs_attention"
    assert connections == []
    assert engine.actions == []
    assert coordinator.count_for_job("runner") == 1


@pytest.mark.asyncio
async def test_partial_manual_selection_is_protected_and_not_released_on_stop(monkeypatch):
    coordinator = SeatCoordinator()
    bot, engine, _, _ = make_flow(monkeypatch, coordinator, "manual", [
        tickets(), tickets(2), seats(selected=(10,), ticket_count=2),
    ], ticket_count=2, seat_mode="manual")
    bot.on_status = lambda result: bot.request_stop() if result["status"] == "waiting_manual_seats" else None
    assert (await bot.run())["status"] == "stopped"
    assert coordinator.claimed_by_others(IDENTITY, "other") == {"1:G:10"}
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next"]


@pytest.mark.asyncio
async def test_manual_selection_conflict_does_not_submit_or_release_other_job(monkeypatch):
    coordinator = SeatCoordinator()
    coordinator.claim("other", IDENTITY, ["1:G:12"])
    bot, engine, _, _ = make_flow(monkeypatch, coordinator, "manual", [
        tickets(), tickets(1), seats(selected=(12,)),
    ], seat_mode="manual")
    bot.on_status = lambda result: bot.request_stop() if result["status"] == "waiting_seats" else None
    assert (await bot.run())["status"] == "stopped"
    assert coordinator.count_for_job("other") == 1
    assert coordinator.count_for_job("manual") == 0
    assert [kind for kind, _ in engine.actions] == ["set_ticket", "next"]
