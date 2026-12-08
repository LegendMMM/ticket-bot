from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from showtimes_bot import web_app


CONFIG_TEXT = """\
event:
  name: Multi test
  url: https://www.showtimes.com.tw/ticketing
  ticket_count: 1
showtimes:
  takeover:
    enabled: true
    debug_port: 9333
    page_url_substring: showtimes.com.tw/ticketing
session:
  name: multi-test
"""


@pytest.fixture
def app(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG_TEXT, encoding="utf-8")
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: False)
    result = web_app.create_app(str(config))
    result.config["TESTING"] = True
    return result


def _create(app, name="Second"):
    response = app.test_client().post("/api/jobs", json={"name": name})
    assert response.status_code == 201, response.get_json()
    return response.get_json()["job"]


def _join(app):
    if app.bot_thread:
        app.bot_thread.join(timeout=3)
        assert not app.bot_thread.is_alive()
    assert app.bot_state["running"] is False


def test_jobs_isolate_state_routes_ports_and_profiles(app):
    first = _create(app, "同場 A")
    second = _create(app, "同場 B")
    assert (first["debug_port"], second["debug_port"]) == (9334, 9335)
    assert len(app.test_client().get("/api/jobs").get_json()["jobs"]) == 3
    child = app.job_manager.get(first["id"])
    child.bot_state["logs"].append("Only child A")
    assert "Only child A" in app.test_client().get(first["url"] + "api/status").get_json()["logs"]
    assert "Only child A" not in app.test_client().get("/api/status").get_json()["logs"]
    assert app.test_client().get(first["url"]).status_code == 200
    assert app.test_client().get("/jobs/unknown/api/status").status_code == 404
    assert app.test_client().get("/jobs/default/").status_code == 404
    default = web_app._debug_user_data_dir("chrome.exe")
    assert default != web_app._debug_user_data_dir("chrome.exe", first["debug_port"])
    assert str(web_app._debug_user_data_dir("chrome.exe", first["debug_port"])).endswith("-9334")


def test_creation_skips_occupied_ports_and_rejects_cross_job_ports(app, monkeypatch):
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: port == 9334)
    job = _create(app)
    assert job["debug_port"] == 9335
    for endpoint in ("api/start", "api/takeover/showtimes", "api/launch-handoff-browser"):
        response = app.test_client().post(job["url"] + endpoint, json={"debug_port": 9333})
        assert response.status_code == 400
    for port in (9222, 9335):
        response = app.test_client().post("/api/launch-handoff-browser", json={"debug_port": port})
        assert response.status_code == 400


def test_child_never_adopts_an_unrelated_open_debug_port(app, monkeypatch):
    job = _create(app)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "_managed_browser_owns_port", lambda _port: False)
    called = []
    monkeypatch.setattr(web_app, "_launch_handoff_browser", lambda *args, **kwargs: called.append(args))
    response = app.test_client().post(job["url"] + "api/launch-handoff-browser", json={})
    assert response.status_code == 409
    assert called == []
    response = app.test_client().post(job["url"] + "api/takeover/showtimes", json={})
    assert response.status_code == 400


def test_saved_job_definitions_restore_idle_without_secrets_or_browser_launch(app, monkeypatch):
    app.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/private"
    job = _create(app, "保留登入的任務")
    child = app.job_manager.get(job["id"])
    child.bot_state["running"] = True
    path = Path(app.config["SHOWTIMES_CONFIG_PATH"]).parent / "data" / "multi_jobs.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {"version": 1, "jobs": [{key: job[key] for key in ("id", "name", "debug_port")} ]}
    assert "private" not in path.read_text(encoding="utf-8")
    monkeypatch.setattr(web_app, "_launch_handoff_browser", lambda *args, **kwargs: pytest.fail("auto launch"))
    restored = web_app.create_app(app.config["SHOWTIMES_CONFIG_PATH"])
    restored_job = restored.job_manager.get(job["id"])
    assert restored_job.bot_state["running"] is False
    assert restored_job.bot_state["status"] == "idle"
    assert restored_job.config["SHOWTIMES_DEBUG_PORT"] == job["debug_port"]
    assert restored_job.bot_thread is None


def test_corrupt_registry_is_preserved_and_blocks_writes(app):
    path = Path(app.config["SHOWTIMES_CONFIG_PATH"]).parent / "data" / "multi_jobs.json"
    path.parent.mkdir()
    original = '{"version":1,"jobs":[{"id":"bad","name":"X","debug_port":9222}]}'
    path.write_text(original, encoding="utf-8")
    restored = web_app.create_app(app.config["SHOWTIMES_CONFIG_PATH"])
    assert restored.test_client().get("/api/jobs").get_json()["registry_error"]
    assert restored.test_client().post("/api/jobs", json={"name": "new"}).status_code == 409
    assert path.read_text(encoding="utf-8") == original


def test_delete_requires_idle_and_releases_only_that_jobs_reservations(app):
    job = _create(app)
    child = app.job_manager.get(job["id"])
    coordinator = app.job_manager.coordinator
    coordinator.claim("event", job["id"] + ":run", ["4-8"])
    coordinator.claim("event", "default:run", ["4-9"])
    child.bot_state["running"] = True
    assert app.test_client().delete("/api/jobs/" + job["id"]).status_code == 409
    child.bot_state["running"] = False
    with child.start_lock:
        assert app.test_client().delete("/api/jobs/" + job["id"]).status_code == 409
    assert app.test_client().delete("/api/jobs/default").status_code == 400
    assert app.test_client().delete("/api/jobs/" + job["id"]).status_code == 200
    assert coordinator.count_for_job(job["id"]) == 0
    assert coordinator.count_for_job("default") == 1
    assert app.test_client().get(job["url"] + "api/status").status_code == 404
    saved = json.loads(app.job_manager.registry_path.read_text(encoding="utf-8"))
    assert saved["jobs"] == []


@pytest.mark.parametrize("job_id", ["default", "child"])
def test_clear_reservations_is_available_during_run_without_stopping_or_browser_actions(
    app, monkeypatch, job_id,
):
    job = _create(app)
    target_id = job["id"] if job_id == "child" else "default"
    target = app.job_manager.get(target_id)
    coordinator = app.job_manager.coordinator
    coordinator.begin_run(target_id + ":current")
    assert coordinator.claim("event", target_id + ":current", ["4-3", "4-4"])
    assert coordinator.claim("event", target_id + ":stale", ["4-5"])
    assert coordinator.claim("event", "unrelated:run", ["4-6"])
    target.bot_state.update(running=True, status="running")
    target.bot_instance = SimpleNamespace(request_stop=lambda: pytest.fail("must not stop"))
    monkeypatch.setattr(web_app, "_read_managed_target_url", lambda *_args: pytest.fail("must not touch browser"))
    response = app.test_client().post(f"/api/jobs/{target_id}/clear-reservations")
    assert response.status_code == 200
    body = response.get_json()
    assert {key: body[key] for key in ("cleared_count", "retained_count", "reservation_count")} == {
        "cleared_count": 1, "retained_count": 2, "reservation_count": 2,
    }
    assert body["status"] == "cleared"
    assert body["message"]
    assert body["job"]["id"] == target_id
    assert body["job"]["reservation_count"] == 2
    assert coordinator.count_for_job("unrelated") == 1
    assert target.bot_state["running"] is True
    assert target.bot_state["status"] == "running"


def test_clear_idle_job_removes_all_retained_claims_and_unknown_job_is_404(app):
    job = _create(app)
    coordinator = app.job_manager.coordinator
    owner = job["id"] + ":finished"
    coordinator.begin_run(owner)
    assert coordinator.claim("event", owner, ["4-3", "4-4"])
    coordinator.end_run(owner)
    assert coordinator.claim("event", "default:run", ["4-5"])
    response = app.test_client().post(f"/api/jobs/{job['id']}/clear-reservations")
    assert response.status_code == 200
    body = response.get_json()
    assert (body["cleared_count"], body["retained_count"], body["reservation_count"]) == (2, 0, 0)
    assert coordinator.count_for_job("default") == 1
    assert app.test_client().post("/api/jobs/unknown/clear-reservations").status_code == 404


def _seed_idle_claims(app):
    job = _create(app)
    child = app.job_manager.get(job["id"])
    child.config["SHOWTIMES_LAST_TARGET_WEBSOCKET"] = (
        f"ws://127.0.0.1:{job['debug_port']}/devtools/page/exact-target"
    )
    app.job_manager.coordinator.claim("event", job["id"] + ":finished", ["4-3", "4-4"])
    return job, child


@pytest.mark.parametrize("url", [
    None,
    "https://www.showtimes.com.tw/ticketing",
    "https://showtimes.com.tw/ticketing/",
    "https://www.showtimes.com.tw/ticketing/selectEvents/91/13018?date=2026-09-15",
    "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123",
])
def test_jobs_poll_automatically_clears_idle_abandoned_reservations(app, monkeypatch, url):
    job, child = _seed_idle_claims(app)
    app.job_manager.coordinator.claim("event", "default:other", ["4-5"])
    calls = []

    def read_target(port, websocket):
        calls.append((port, websocket))
        return url

    monkeypatch.setattr(web_app, "_read_managed_target_url", read_target)
    response = app.test_client().get("/api/jobs")
    assert response.status_code == 200
    assert calls == [(job["debug_port"], child.config["SHOWTIMES_LAST_TARGET_WEBSOCKET"])]
    assert app.job_manager.coordinator.count_for_job(job["id"]) == 0
    assert app.job_manager.coordinator.count_for_job("default") == 1
    snapshot = next(item for item in response.get_json()["jobs"] if item["id"] == job["id"])
    assert snapshot["reservation_count"] == 0


@pytest.mark.parametrize("url", [
    "https://www.showtimes.com.tw/ticketing/cart/selectSeats",
    "https://www.showtimes.com.tw/ticketing/cart/selectConcessions",
    "https://www.showtimes.com.tw/ticketing/cart/confirmOrder",
    "https://www.showtimes.com.tw/ticketing/unknown",
    "https://other.example/ticketing",
    "https://www.showtimes.com.tw/ticketing/cart/selectTicketTypes/123/extra",
    "https://[invalid-host/ticketing",
])
def test_idle_cleanup_preserves_held_or_uncertain_website_state(app, monkeypatch, url):
    job, _child = _seed_idle_claims(app)
    monkeypatch.setattr(web_app, "_read_managed_target_url", lambda *_args: url)
    assert app.test_client().get("/api/jobs").status_code == 200
    assert app.job_manager.coordinator.count_for_job(job["id"]) == 2


def test_idle_cleanup_preserves_claims_on_browser_read_error(app, monkeypatch):
    job, _child = _seed_idle_claims(app)

    def failed_read(*_args):
        raise OSError("CDP unavailable; website state is unknown")

    monkeypatch.setattr(web_app, "_read_managed_target_url", failed_read)
    assert app.test_client().get("/api/jobs").status_code == 200
    assert app.job_manager.coordinator.count_for_job(job["id"]) == 2


@pytest.mark.parametrize("state", ["running", "starting", "launching", "no-target"])
def test_idle_cleanup_does_not_probe_active_or_unbound_jobs(app, monkeypatch, state):
    job, child = _seed_idle_claims(app)
    if state == "running":
        child.bot_state["running"] = True
    elif state == "starting":
        child.start_lock.acquire()
    elif state == "launching":
        child.browser_launch_lock.acquire()
    else:
        child.config.pop("SHOWTIMES_LAST_TARGET_WEBSOCKET")
    monkeypatch.setattr(web_app, "_read_managed_target_url", lambda *_args: pytest.fail("must not read target"))
    try:
        assert app.test_client().get("/api/jobs").status_code == 200
    finally:
        if state == "starting":
            child.start_lock.release()
        elif state == "launching":
            child.browser_launch_lock.release()
    assert app.job_manager.coordinator.count_for_job(job["id"]) == 2


def test_idle_cleanup_rechecks_running_state_after_browser_read(app, monkeypatch):
    job, child = _seed_idle_claims(app)

    def start_during_read(*_args):
        child.bot_state["running"] = True
        coordinator = app.job_manager.coordinator
        coordinator.begin_run(job["id"] + ":new")
        assert coordinator.claim("event", job["id"] + ":new", ["4-5", "4-6"])
        return "https://www.showtimes.com.tw/ticketing"

    monkeypatch.setattr(web_app, "_read_managed_target_url", start_during_read)
    assert app.test_client().get("/api/jobs").status_code == 200
    assert child.bot_state["running"] is True
    assert app.job_manager.coordinator.blocked("event", "observer") == {"4-5", "4-6"}


@pytest.mark.parametrize("change", ["launching", "starting", "rebound"])
def test_idle_cleanup_rechecks_launch_or_target_changes_after_browser_read(app, monkeypatch, change):
    job, child = _seed_idle_claims(app)

    def changed_during_read(*_args):
        if change == "launching":
            child.browser_launch_lock.acquire()
        elif change == "starting":
            child.start_lock.acquire()
        else:
            child.config["SHOWTIMES_LAST_TARGET_WEBSOCKET"] = "ws://127.0.0.1:9334/devtools/page/new"
        return None

    monkeypatch.setattr(web_app, "_read_managed_target_url", changed_during_read)
    try:
        assert app.test_client().get("/api/jobs").status_code == 200
    finally:
        if change == "launching":
            child.browser_launch_lock.release()
        elif change == "starting":
            child.start_lock.release()
    assert app.job_manager.coordinator.count_for_job(job["id"]) == 2


def test_notification_switch_updates_all_jobs_and_new_jobs(app):
    job = _create(app)
    assert app.test_client().post(job["url"] + "api/notifications/discord/enabled", json={"enabled": False}).status_code == 200
    assert app.bot_state["discord_enabled"] is False
    assert app.job_manager.get(job["id"]).bot_state["discord_enabled"] is False
    later = _create(app)
    assert app.job_manager.get(later["id"]).bot_state["discord_enabled"] is False


def test_first_multi_job_requires_stopping_an_uncoordinated_default_run(app):
    app.bot_state["running"] = True
    response = app.test_client().post("/api/jobs", json={"name": "Second"})
    assert response.status_code == 409
    assert "先停止預設任務" in response.get_json()["error"]
    assert len(app.job_manager.apps) == 1
    app.bot_state["running"] = False
    with app.start_lock:
        assert app.test_client().post("/api/jobs", json={"name": "Second"}).status_code == 409
    assert _create(app)["debug_port"] == 9334


def test_two_workers_pin_own_target_and_success_does_not_stop_other(app, monkeypatch):
    first, second = _create(app, "A"), _create(app, "B")
    started = {"A": threading.Event(), "B": threading.Event()}
    finish = {"A": threading.Event(), "B": threading.Event()}
    seen = {}

    class FakeFlow:
        def __init__(self, cfg, event, session):
            self.name = event.name
            self.port = cfg.showtimes.takeover.debug_port
            seen[self.name] = self

        def set_status_callback(self, callback):
            self.callback = callback

        def set_target_websocket(self, websocket):
            self.websocket = websocket

        def set_seat_coordinator(self, coordinator, owner):
            self.coordinator, self.owner = coordinator, owner

        async def run(self):
            started[self.name].set()
            await asyncio.to_thread(finish[self.name].wait, 3)
            return True

        async def close(self):
            pass

    async def fake_options(**kwargs):
        assert kwargs["cdp_url"].startswith("ws://")
        return []

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "_managed_browser_owns_port", lambda _port: True)
    monkeypatch.setattr(web_app, "_discover_managed_target", lambda port, _filter: f"ws://127.0.0.1:{port}/devtools/page/unique")
    monkeypatch.setattr(web_app, "read_showtime_options", fake_options)
    try:
        for job in (first, second):
            response = app.test_client().post(job["url"] + "api/start", json={"event_name": job["name"]})
            assert response.status_code == 200, response.get_json()
            assert started[job["name"]].wait(1)
        assert seen["A"].port == 9334 and seen["B"].port == 9335
        assert seen["A"].websocket != seen["B"].websocket
        assert seen["A"].coordinator is seen["B"].coordinator
        assert seen["A"].owner.startswith(first["id"] + ":")
        assert seen["B"].owner.startswith(second["id"] + ":")
        finish["A"].set()
        _join(app.job_manager.get(first["id"]))
        assert app.job_manager.get(first["id"]).bot_state["status"] == "success"
        assert app.job_manager.get(second["id"]).bot_state["running"] is True
        assert "任務：A" in app.job_manager.get(first["id"]).bot_state["booking_details"]
        assert app.bot_state["running"] is False
    finally:
        finish["A"].set()
        finish["B"].set()
        for job in (first, second):
            _join(app.job_manager.get(job["id"]))


def test_duplicate_start_is_rejected_during_validation(app, monkeypatch):
    started, release = threading.Event(), threading.Event()

    async def slow_read(**kwargs):
        started.set()
        await asyncio.to_thread(release.wait, 3)
        raise ValueError("test validation ends")

    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "read_showtime_options", slow_read)
    responses = []
    worker = threading.Thread(target=lambda: responses.append(app.test_client().post("/api/start", json={})))
    worker.start()
    try:
        assert started.wait(1)
        response = app.test_client().post("/api/start", json={})
        assert response.status_code == 409
        assert "already starting" in response.get_json()["error"]
    finally:
        release.set()
        worker.join(timeout=3)
    assert not worker.is_alive()
    assert len(responses) == 1


def test_slow_discord_on_one_job_does_not_block_stopping_another(app, monkeypatch):
    first, second = _create(app, "A"), _create(app, "B")
    child_a = app.job_manager.get(first["id"])
    child_b = app.job_manager.get(second["id"])
    sending, release, stopped = threading.Event(), threading.Event(), threading.Event()

    class FakeFlow:
        def __init__(self, *args, **kwargs):
            pass

        def set_status_callback(self, callback):
            pass

        async def run(self):
            return True

        async def close(self):
            pass

    async def options(**kwargs):
        return []

    async def slow_discord(**kwargs):
        sending.set()
        await asyncio.to_thread(release.wait, 3)
        return True

    monkeypatch.setattr(web_app, "ShowtimesTakeoverFlow", FakeFlow)
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda _port: True)
    monkeypatch.setattr(web_app, "_managed_browser_owns_port", lambda _port: True)
    monkeypatch.setattr(web_app, "_discover_managed_target", lambda port, _filter: f"ws://127.0.0.1:{port}/devtools/page/unique")
    monkeypatch.setattr(web_app, "read_showtime_options", options)
    monkeypatch.setattr(web_app, "send_discord", slow_discord)
    child_a.bot_state["discord_webhook_url"] = "https://discord.com/api/webhooks/fake"
    child_b.bot_state.update(running=True, status="running")
    child_b.bot_instance = SimpleNamespace(request_stop=stopped.set)
    responses = []
    stop_request = threading.Thread(target=lambda: responses.append(app.test_client().post(second["url"] + "api/stop")))
    try:
        assert app.test_client().post(first["url"] + "api/start", json={}).status_code == 200
        assert sending.wait(1)
        stop_request.start()
        stop_request.join(timeout=0.5)
        assert not stop_request.is_alive(), "Another job's Discord request blocked stopping this job"
        assert responses[0].status_code == 200
        assert stopped.is_set()
        assert not release.is_set()
    finally:
        release.set()
        if stop_request.ident is not None:
            stop_request.join(timeout=3)
        _join(child_a)


@pytest.mark.parametrize("count", [0, 2])
def test_target_discovery_refuses_zero_or_ambiguous_showtimes_tabs(monkeypatch, count):
    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url):
            assert url == "http://127.0.0.1:9334/json/list"
            target = {"type": "page", "url": "https://www.showtimes.com.tw/ticketing/cart/selectSeats"}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [target] * count)

    monkeypatch.setattr(web_app.httpx, "Client", Client)
    with pytest.raises(ValueError, match=f"找到 {count} 個"):
        web_app._discover_managed_target(9334, "showtimes.com.tw/ticketing")


def _mock_target_list(monkeypatch, payload):
    class Client:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url):
            assert url == "http://127.0.0.1:9334/json/list"
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    monkeypatch.setattr(web_app.httpx, "Client", Client)


def test_target_url_reader_uses_only_pinned_target_not_another_showtimes_tab(monkeypatch):
    websocket = "ws://127.0.0.1:9334/devtools/page/exact"
    confirm_url = "https://www.showtimes.com.tw/ticketing/cart/confirmOrder"
    _mock_target_list(monkeypatch, [
        {"webSocketDebuggerUrl": "ws://127.0.0.1:9334/devtools/page/other", "url": "https://www.showtimes.com.tw/ticketing"},
        {"webSocketDebuggerUrl": websocket, "url": confirm_url},
    ])
    assert web_app._read_managed_target_url(9334, websocket) == confirm_url
    _mock_target_list(monkeypatch, [
        {"webSocketDebuggerUrl": "ws://127.0.0.1:9334/devtools/page/other", "url": confirm_url},
    ])
    assert web_app._read_managed_target_url(9334, websocket) is None


@pytest.mark.parametrize("payload", [
    {}, None, "not a target list", [None], ["not a target"],
    [{"webSocketDebuggerUrl": "ws://127.0.0.1:9334/devtools/page/exact", "url": ""}],
    [{"webSocketDebuggerUrl": "ws://127.0.0.1:9334/devtools/page/exact", "url": None}],
])
def test_target_url_reader_malformed_response_is_unknown_not_closed(monkeypatch, payload):
    websocket = "ws://127.0.0.1:9334/devtools/page/exact"
    _mock_target_list(monkeypatch, payload)
    with pytest.raises(ValueError):
        web_app._read_managed_target_url(9334, websocket)


@pytest.mark.parametrize("websocket", [
    "ws://remote.example:9334/devtools/page/exact",
    "ws://127.0.0.1:9333/devtools/page/exact",
    "https://127.0.0.1:9334/devtools/page/exact",
])
def test_target_url_reader_rejects_wrong_host_port_or_scheme_before_network(monkeypatch, websocket):
    monkeypatch.setattr(web_app.httpx, "Client", lambda **_kwargs: pytest.fail("must not connect"))
    with pytest.raises(ValueError, match="Invalid managed target"):
        web_app._read_managed_target_url(9334, websocket)


def test_managed_browser_ownership_requires_exact_profile_and_port(monkeypatch):
    if web_app.os.name != "nt":
        pytest.skip("Windows process validation")
    profile = str(web_app._debug_user_data_dir("chrome.exe", 9334))
    process = {"Name": "chrome.exe", "CommandLine": f'chrome.exe --remote-debugging-port=9334 "--user-data-dir={profile}"'}
    monkeypatch.setattr(web_app.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps([process])))
    assert web_app._managed_browser_owns_port(9334) is True
    assert web_app._managed_browser_owns_port(9335) is False
    process["CommandLine"] = 'chrome.exe --remote-debugging-port=9334 --user-data-dir=C:\\unrelated'
    assert web_app._managed_browser_owns_port(9334) is False


def test_posix_browser_ownership_follows_the_port_listener(monkeypatch):
    if web_app.os.name == "nt":
        pytest.skip("macOS / Linux process validation")
    monkeypatch.setattr(web_app, "_app_data_dir", lambda: web_app.Path("/Users/me/Library/Application Support"))
    profile = web_app._debug_user_data_dir("Google Chrome", 9334)
    lines = {"9334": f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --remote-debugging-port=9334 --user-data-dir={profile} --new-window"}

    def fake_run(command, **_kwargs):
        if command[0] == "lsof":
            port = command[2].removeprefix("-iTCP:")
            return SimpleNamespace(stdout="4242\n" if port in lines else "")
        return SimpleNamespace(stdout=lines["9334"] + "\n")

    monkeypatch.setattr(web_app.subprocess, "run", fake_run)
    assert web_app._managed_browser_owns_port(9334) is True
    assert web_app._managed_browser_owns_port(9335) is False
    lines["9334"] = "chrome --remote-debugging-port=9334 --user-data-dir=/tmp/unrelated"
    assert web_app._managed_browser_owns_port(9334) is False
    lines["9334"] = f"chrome --remote-debugging-port=93345 --user-data-dir={profile}"
    assert web_app._managed_browser_owns_port(9334) is False


def test_mac_edge_gets_its_own_profile_under_app_data(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "_app_data_dir", lambda: tmp_path)
    edge = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
    assert web_app._debug_user_data_dir(edge) == tmp_path / "ticket-bot" / "showtimes-edge-debug-profile"


def test_browser_kind_comes_from_the_file_name_not_the_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "_app_data_dir", lambda: tmp_path)
    chrome = r"C:\Users\Edgar\AppData\Local\Google\Chrome\Application\chrome.exe"
    assert web_app._debug_user_data_dir(chrome).name == "showtimes-chrome-debug-profile"
    assert web_app._debug_user_data_dir(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe").name == "showtimes-edge-debug-profile"
    assert web_app._debug_user_data_dir("msedge.exe", 9334).name == "showtimes-edge-debug-profile-9334"
