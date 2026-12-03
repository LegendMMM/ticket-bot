from __future__ import annotations
import sys
import threading
from types import SimpleNamespace
import pytest
from skcinemas_bot import browser, web_app

BASE = "http://127.0.0.1:5092"
TARGET = {
    "movie": "測試電影",
    "cinema": "台北",
    "date": "2026-10-01",
    "time": "12:00",
    "screen": "1廳",
    "format": "2D",
    "source_url": "",
}


@pytest.fixture
def console(monkeypatch):
    release, started = threading.Event(), threading.Event()
    monkeypatch.setattr(web_app, 'DiscordNotifier', lambda: SimpleNamespace(
        deliver=lambda *args, **kwargs: 'disabled',
        public_status=lambda: dict(configured=False, enabled=False, mention_enabled=False)), raising=False)

    def run(config, stop, publish):
        started.set()
        release.wait(2)
        publish(
            {
                "status": "stopped" if stop.is_set() else "seats_selected",
                "message": "已停止" if stop.is_set() else "已選位，請接手",
            }
        )

    fake = SimpleNamespace(
        validate_config=lambda x: x,
        inspect_page=lambda: {"target": dict(TARGET), "available": 3},
        run=run,
    )
    monkeypatch.setitem(sys.modules, "skcinemas_bot.flow", fake)
    monkeypatch.setattr(browser, "verify_browser", lambda: None)
    monkeypatch.setattr(browser, "launch_browser", lambda: "Chrome 已開啟")
    app = web_app.create_app()
    app.config["TESTING"] = True
    yield app, app.test_client(), fake, release, started
    release.set()
    if app.controller.thread:
        app.controller.thread.join(3)


def post(console, path, payload=None, headers=None):
    app, client, *_ = console
    return client.post(
        path,
        base_url=BASE,
        json={} if payload is None else payload,
        headers={"Origin": BASE, "X-CSRF-Token": app.csrf_token, **(headers or {})},
    )


def ready(console):
    assert post(console, "/api/inspect").status_code == 200
    assert post(console, "/api/start", {"target": TARGET}).status_code == 200
    assert console[4].wait(1)


def test_home_idle_no_browser(console, monkeypatch):
    monkeypatch.setattr(
        browser, "verify_browser", lambda: pytest.fail("idle touched browser")
    )
    response = console[1].get("/", base_url=BASE)
    assert response.status_code == 200
    assert "新光搶票助手" in response.get_data(as_text=True)
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "unsafe-inline" not in response.headers["Content-Security-Policy"]
    assert (
        console[1].get("/api/status", base_url=BASE).json["service"] == web_app.SERVICE
    )
    assert console[0].controller.thread is None


@pytest.mark.parametrize(
    "path", ["/api/browser", "/api/inspect", "/api/start", "/api/stop", "/api/discord/test"]
)
def test_mutations_require_token_and_origin(console, path):
    assert console[1].post(path, base_url=BASE, json={}).status_code == 403
    assert post(console, path, headers={"X-CSRF-Token": "bad"}).status_code == 403
    assert (
        post(console, path, headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        post(console, path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    )


def test_wrong_host_rejected(console):
    assert (
        console[1].get("/api/status", base_url="http://evil.example:5092").status_code
        == 403
    )
    assert (
        console[1].get("/api/status", base_url="http://127.0.0.1:5091").status_code
        == 403
    )


def test_discord_test_endpoint_isolated_from_booking(console):
    response = post(console, '/api/discord/test')
    assert response.status_code == 200
    assert response.json == {'delivery': 'disabled'}
    assert console[0].controller.thread is None


def test_inspect_required_and_target_bound(console):
    assert post(console, "/api/start", {"target": TARGET}).status_code == 400
    result = post(console, "/api/inspect")
    assert result.json["available"] == 3
    assert (
        post(console, "/api/start", {"target": {**TARGET, "time": "13:00"}}).status_code
        == 400
    )
    assert console[0].controller.running is False


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"unknown": 1},
        {"count": True},
        {"interval": 2},
        {"timeout": 7201},
        {"mode": "bad"},
        {"auto_next": "false"},
        {"preferred_row": []},
    ],
)
def test_invalid_config(console, payload):
    assert post(console, "/api/start", payload).status_code == 400


def test_start_locks_competing_actions_and_stop_waits(console):
    ready(console)
    for path in ["/api/browser", "/api/inspect"]:
        assert post(console, path).status_code == 409
    assert post(console, "/api/start", {"target": TARGET}).status_code == 409
    result = post(console, "/api/stop").json
    assert result["running"] is True
    assert result["status"] == "stopping"
    console[3].set()
    console[0].controller.thread.join(2)
    assert console[0].controller.snapshot()["status"] == "stopped"
    assert console[0].controller.running is False


def test_inspection_clears_stale_target_and_blocks_start(console):
    app, _, fake, *_ = console
    post(console, "/api/inspect")
    entered, release = threading.Event(), threading.Event()

    def inspect():
        entered.set()
        release.wait(2)
        return {"target": None}

    fake.inspect_page = inspect
    worker = threading.Thread(target=app.controller.inspect)
    worker.start()
    assert entered.wait(1)
    try:
        assert post(console, "/api/start", {"target": TARGET}).status_code == 409
    finally:
        release.set()
        worker.join(2)
    assert app.controller.target is None


def test_worker_hides_exception_details(console):
    app, _, fake, *_ = console

    def fail(*args):
        raise RuntimeError("SECRET_SESSION")

    fake.run = fail
    post(console, "/api/inspect")
    post(console, "/api/start", {"target": TARGET})
    app.controller.thread.join(2)
    state = app.controller.snapshot()
    assert state["status"] == "error"
    assert "SECRET_SESSION" not in str(state)


def test_browser_is_dedicated(monkeypatch, tmp_path):
    exe = tmp_path / "chrome.exe"
    exe.touch()
    profile = tmp_path / "skcinemas-chrome-debug-profile"
    monkeypatch.setattr(browser, "chrome_candidates", lambda: [exe])
    monkeypatch.setattr(browser, "profile_dir", lambda: profile)
    evidence = {"ExecutablePath": str(exe), "Addresses": ["127.0.0.1"]}
    args = ["chrome.exe", "--remote-debugging-port=9556", f"--user-data-dir={profile}"]
    browser._validate_managed_process(evidence, args)
    for bad in [
        args[:-1] + [f"--user-data-dir={tmp_path}/personal"],
        args[:-2] + ["--remote-debugging-port=9555", args[-1]],
    ]:
        with pytest.raises(browser.BrowserError):
            browser._validate_managed_process(evidence, bad)
    with pytest.raises(browser.BrowserError):
        browser._validate_managed_process({**evidence, "Addresses": ["0.0.0.0"]}, args)
    assert browser.HOME_URL == "https://www.skcinemas.com/Booking/Booking"
    assert browser.CDP_PORT == 9556


def test_existing_unknown_port_is_never_launched(monkeypatch):
    monkeypatch.setattr(browser, "port_is_open", lambda: True)

    def reject():
        raise browser.BrowserError("unmanaged")

    monkeypatch.setattr(browser, "verify_browser", reject)
    monkeypatch.setattr(
        browser.subprocess, "Popen", lambda *a, **k: pytest.fail("must not launch")
    )
    with pytest.raises(browser.BrowserError):
        browser.launch_browser()


@pytest.mark.parametrize("name", ["", "   ", "票" * 81, None, [], 123])
def test_ticket_name_requires_exact_nonempty_name(console, name):
    assert (
        post(console, "/api/start", {"target": TARGET, "ticket_name": name}).status_code
        == 400
    )


def test_ticket_name_default_and_roundtrip(console):
    app = console[0]
    assert app.controller.config["ticket_name"] == "全票"
    assert app.controller.config["auto_next"] is False
    post(console, "/api/inspect")
    response = post(
        console,
        "/api/start",
        {"target": TARGET, "ticket_name": "學生票", "auto_next": True},
    )
    assert response.status_code == 200
    assert response.json["config"]["ticket_name"] == "學生票"
    assert response.json["config"]["auto_next"] is True


def test_console_explains_unpaid_boundary(console):
    page = console[1].get("/", base_url=BASE).get_data(as_text=True)
    assert 'name="ticket_name" value="全票"' in page
    assert "一般票種完整名稱" in page
    assert "停在立即付款前" in page
    assert "尚未付款" in page
    script = console[1].get("/static/console.js", base_url=BASE).get_data(as_text=True)
    assert "state.status === 'awaiting_payment'" in script
    assert "尚未付款" in script
