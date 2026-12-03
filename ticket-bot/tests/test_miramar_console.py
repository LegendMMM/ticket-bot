from __future__ import annotations

import asyncio
import json
import threading

import pytest

from miramar_bot import browser, web_app

BASE = "http://127.0.0.1:5080"
TARGET = "https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203"


class FakeConfig:
    def __init__(self, payload):
        self.payload = {**web_app.DEFAULT_CONFIG, **payload}

    @classmethod
    def from_dict(cls, payload):
        if not isinstance(payload, dict) or not payload.get("target_url"):
            raise ValueError("缺少場次網址")
        return cls(payload)

    def to_dict(self):
        return dict(self.payload)


class FakeFlow:
    release = None
    started = None
    fail = False
    stop_calls = 0

    def __init__(self, config, on_status, **kwargs):
        self.config = config
        self.on_status = on_status
        self.stop_requested = False

    async def run(self):
        self.on_status({"status": "awaiting_confirmation", "message": "等待手動核對條款", "details": {}})
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        if self.fail:
            raise RuntimeError("SECRET_PAGE_HTML")
        return {"status": "stopped" if self.stop_requested else "awaiting_payment", "message": "已停止" if self.stop_requested else "付款畫面已核對，尚未付款", "details": {}}

    def request_stop(self):
        type(self).stop_calls += 1
        self.stop_requested = True


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(web_app.DiscordNotifier, 'deliver', lambda *args, **kwargs: 'sent')
    FakeFlow.release = threading.Event()
    FakeFlow.started = threading.Event()
    FakeFlow.fail = False
    FakeFlow.stop_calls = 0

    async def inspect(cdp_url):
        assert cdp_url == "http://127.0.0.1:9444"
        return {"state": "tickets", "url": TARGET, "tickets": [{"name": "活動票", "max": 4}], "identity": {"movie_id": "ee9dbefb-9630-43cb-9dd3-545306006663", "session": "437203"}}

    monkeypatch.setattr(web_app, "_core", lambda: (FakeConfig, FakeFlow, inspect))
    monkeypatch.setattr(browser, "verify_managed_browser", lambda: None)
    monkeypatch.setattr(browser, "launch_browser", lambda: "專用 Chrome 已開啟")
    instance = web_app.create_app(tmp_path / "config.json")
    instance.config["TESTING"] = True
    yield instance
    FakeFlow.release.set()
    if instance.controller.thread:
        instance.controller.thread.join(timeout=2)
    if instance.controller.notification_thread:
        instance.controller.notification_thread.join(timeout=2)


def post(app, path, payload=None, **kwargs):
    return app.test_client().post(
        path, base_url=BASE, json=payload or {},
        headers={"X-CSRF-Token": app.csrf_token, **kwargs.pop("headers", {})}, **kwargs,
    )


def status(app):
    return app.test_client().get("/api/status", base_url=BASE).get_json()


def start(app):
    response = post(app, "/api/start", {"target_url": TARGET, "ticket_type": "活動票"})
    assert response.status_code == 200
    assert FakeFlow.started.wait(1)


def test_console_starts_idle_without_touching_browser(app, monkeypatch):
    monkeypatch.setattr(browser, "verify_managed_browser", lambda: pytest.fail("idle must not connect"))
    client = app.test_client()
    page = client.get("/", base_url=BASE)
    assert page.status_code == 200
    assert "到確認頁不代表購票成功" in page.get_data(as_text=True)
    assert "max_wait_seconds" not in page.get_data(as_text=True)
    assert "max_wait_seconds" not in status(app)["config"]
    assert status(app)["running"] is False
    assert status(app)["status"] == "idle"
    assert app.controller.thread is None
    assert not app.controller.config_path.exists()
    assert page.headers["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize("path", ["/api/browser", "/api/inspect", "/api/start", "/api/stop", "/api/discord/settings", "/api/discord/test"])
def test_all_mutation_routes_require_csrf(app, path):
    response = app.test_client().post(path, base_url=BASE, json={})
    assert response.status_code == 403


def test_foreign_origin_and_host_rejected_even_with_token(app):
    assert post(app, "/api/browser", headers={"Origin": "https://attacker.example"}).status_code == 403
    response = app.test_client().post("/api/browser", base_url="http://attacker.example:5080", json={}, headers={"X-CSRF-Token": app.csrf_token})
    assert response.status_code == 403
    assert app.test_client().get("/api/status", base_url="http://127.0.0.1:5050").status_code == 403
    assert post(app, "/api/browser", headers={"Origin": "null"}).status_code == 403


def test_allowed_local_request_and_fixed_inspection_port(app):
    assert post(app, "/api/browser", headers={"Origin": BASE}).status_code == 200
    response = post(app, "/api/inspect", {"cdp_url": "http://127.0.0.1:9222", "target_url": "https://evil.example"})
    assert response.status_code == 200
    assert response.get_json()["url"] == TARGET
    assert not status(app)["inspecting"]


def test_unknown_browser_blocks_inspection_and_start(app, monkeypatch):
    def refused():
        raise browser.BrowserError("9444 已由未確認的程式占用")
    monkeypatch.setattr(browser, "verify_managed_browser", refused)
    assert post(app, "/api/inspect").status_code == 400
    assert post(app, "/api/start", {"target_url": TARGET}).status_code == 400
    assert not status(app)["running"]
    assert not status(app)["inspecting"]
    assert not app.controller.config_path.exists()


def test_only_one_task_and_no_competing_inspection(app):
    start(app)
    assert status(app)["running"]
    for path in ("/api/start", "/api/browser", "/api/inspect"):
        assert post(app, path, {"target_url": TARGET}).status_code == 409
    assert json.loads(app.controller.config_path.read_text(encoding="utf-8"))["target_url"] == TARGET
    assert not app.controller.config_path.with_suffix(".tmp").exists()


@pytest.mark.parametrize("old_limit", [900, 7200, "obsolete"])
def test_legacy_saved_wait_limit_is_ignored_without_losing_other_settings(app, old_limit):
    path = app.controller.config_path
    previous = {"target_url": TARGET, "ticket_type": "活動票", "ticket_count": 2,
                "wait_seconds": 7, "max_wait_seconds": old_limit}
    path.write_text(json.dumps(previous), encoding="utf-8")
    controller = web_app.Controller(path)
    config = controller.snapshot()["config"]
    assert config["target_url"] == TARGET
    assert config["ticket_count"] == 2
    assert config["wait_seconds"] == 7
    assert "max_wait_seconds" not in config
    assert controller.result["status"] == "idle"
    assert "無法載入" not in controller.result["message"]
    assert json.loads(path.read_text(encoding="utf-8")) == previous


@pytest.mark.parametrize("old_limit", [900, 7200, "obsolete"])
def test_old_browser_payload_discards_wait_limit_before_core_and_persistence(app, old_limit):
    payload = {"target_url": TARGET, "ticket_type": "活動票", "wait_seconds": 7,
               "max_wait_seconds": old_limit}
    response = post(app, "/api/start", payload)
    assert response.status_code == 200
    assert FakeFlow.started.wait(1)
    assert "max_wait_seconds" not in app.controller.flow.config.to_dict()
    assert "max_wait_seconds" not in response.get_json()["config"]
    persisted = json.loads(app.controller.config_path.read_text(encoding="utf-8"))
    assert "max_wait_seconds" not in persisted
    assert persisted["wait_seconds"] == 7
    assert payload["max_wait_seconds"] == old_limit


def test_stop_does_not_claim_stopped_until_worker_finishes(app):
    start(app)
    assert status(app)["status"] == "awaiting_confirmation"
    assert status(app)["discord"]["delivery"] == "not_sent"
    response = post(app, "/api/stop")
    assert response.get_json()["running"]
    assert response.get_json()["status"] == "stopping"
    assert FakeFlow.stop_calls == 1
    assert post(app, "/api/start", {"target_url": TARGET}).status_code == 409
    FakeFlow.release.set()
    app.controller.thread.join(timeout=2)
    assert not status(app)["running"]
    assert status(app)["status"] == "stopped"


def test_confirmation_waits_then_verified_payment_is_unpaid_and_exceptions_are_clean(app):
    start(app)
    assert status(app)["status"] == "awaiting_confirmation"
    assert status(app)["running"]
    assert app.controller.notification_thread is None
    FakeFlow.release.set()
    app.controller.thread.join(timeout=2)
    assert status(app)["status"] == "awaiting_payment"
    assert "尚未付款" in status(app)["message"]
    assert not status(app)["running"]
    FakeFlow.fail = True
    start(app)
    app.controller.thread.join(timeout=2)
    assert status(app)["status"] == "error"
    assert "SECRET_PAGE_HTML" not in str(status(app))


def test_invalid_json_type_and_missing_config_are_rejected(app):
    response = app.test_client().post("/api/start", base_url=BASE, json=["x"], headers={"X-CSRF-Token": app.csrf_token})
    assert response.status_code == 400
    assert post(app, "/api/start").status_code == 400
    response = app.test_client().post("/api/start", base_url=BASE, data="x", headers={"X-CSRF-Token": app.csrf_token})
    assert response.status_code == 415


def test_inspection_reservation_prevents_start(app, monkeypatch):
    active = threading.Event()
    released = threading.Event()

    async def inspect(cdp_url):
        active.set()
        while not released.is_set():
            await asyncio.sleep(0.01)
        return {"state": "tickets"}

    monkeypatch.setattr(web_app, "_core", lambda: (FakeConfig, FakeFlow, inspect))
    thread = threading.Thread(target=app.controller.inspect)
    thread.start()
    try:
        assert active.wait(1)
        assert status(app)["inspecting"]
        assert post(app, "/api/start", {"target_url": TARGET}).status_code == 409
    finally:
        released.set()
        thread.join(timeout=2)
    assert not status(app)["inspecting"]


@pytest.fixture
def process_evidence(tmp_path, monkeypatch):
    executable = tmp_path / "chrome.exe"
    executable.write_text("not executed", encoding="utf-8")
    profile = tmp_path / "miramar-profile"
    monkeypatch.setattr(browser, "chrome_candidates", lambda: [executable])
    monkeypatch.setattr(browser, "profile_dir", lambda: profile)
    evidence = {"ExecutablePath": str(executable), "Addresses": ["127.0.0.1"]}
    args = [str(executable), "--remote-debugging-port=9444", f"--user-data-dir={profile}"]
    return evidence, args


def test_managed_browser_requires_known_executable_and_exact_profile(process_evidence):
    evidence, args = process_evidence
    browser._validate_managed_process(evidence, args)
    for change in (
        {"ExecutablePath": "C:/untrusted/chrome.exe"},
        {"Addresses": ["0.0.0.0"]},
        {"Addresses": ["127.0.0.1", "::"]},
        {"Addresses": []},
    ):
        with pytest.raises(browser.BrowserError):
            browser._validate_managed_process({**evidence, **change}, args)
    with pytest.raises(browser.BrowserError):
        browser._validate_managed_process(evidence, args[:-1] + ["--user-data-dir=C:/personal-profile"])
    with pytest.raises(browser.BrowserError):
        browser._validate_managed_process(evidence, [arg.replace("9444", "9333") for arg in args])
    with pytest.raises(browser.BrowserError):
        browser._validate_managed_process(evidence, args + ["--remote-debugging-port=9222"])


def test_launch_never_attaches_unknown_occupied_port(monkeypatch):
    monkeypatch.setattr(browser, "port_is_open", lambda: True)
    monkeypatch.setattr(browser.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn"))
    def refuse():
        raise browser.BrowserError("unmanaged")
    monkeypatch.setattr(browser, "verify_managed_browser", refuse)
    with pytest.raises(browser.BrowserError, match="unmanaged"):
        browser.launch_browser()


def test_launch_uses_fixed_profile_and_official_home(monkeypatch, process_evidence):
    calls = []
    resets = []
    ports = iter([False, True])
    monkeypatch.setattr(browser, "port_is_open", lambda: next(ports))
    monkeypatch.setattr(browser, "verify_managed_browser", lambda: None)
    monkeypatch.setattr(browser, "_reset_restored_browser_page", lambda: resets.append(True))
    monkeypatch.setattr(browser.subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)))
    browser.launch_browser()
    assert len(calls) == 1
    assert resets == [True]
    args, kwargs = calls[0]
    assert "--remote-debugging-port=9444" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    assert f"--user-data-dir={browser.profile_dir()}" in args
    assert args[-1] == browser.HOME_URL
    assert not kwargs.get("shell")


def test_restored_booking_page_is_navigated_to_official_home():
    class FakePage:
        url = "https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203"

        def goto(self, url, *, wait_until, timeout):
            self.goto_args = (url, wait_until, timeout)
            self.url = url

    page = FakePage()
    chrome = type("FakeChrome", (), {"contexts": [type("FakeContext", (), {"pages": [page]})()]})()

    browser._reset_restored_page(chrome)

    assert page.url == browser.HOME_URL
    assert page.goto_args == (browser.HOME_URL, "domcontentloaded", 15_000)


@pytest.mark.parametrize("path", ["SeatPlan", "Confirm", "Complete"])
def test_restored_in_progress_booking_page_is_preserved(path):
    class FakePage:
        url = f"https://www.miramarcinemas.tw/Booking/{path}"
        navigated = False

        def goto(self, *_args, **_kwargs):
            self.navigated = True

    page = FakePage()
    chrome = type("FakeChrome", (), {"contexts": [type("FakeContext", (), {"pages": [page]})()]})()

    with pytest.raises(browser.BrowserError, match="訂票進行中頁"):
        browser._reset_restored_page(chrome)

    assert not page.navigated


def test_restored_multiple_miramar_pages_are_not_changed():
    class FakePage:
        url = "https://www.miramarcinemas.tw/Booking/Confirm"
        navigated = False

        def goto(self, *_args, **_kwargs):
            self.navigated = True

    pages = [FakePage(), FakePage()]
    chrome = type("FakeChrome", (), {"contexts": [type("FakeContext", (), {"pages": pages})()]})()

    with pytest.raises(browser.BrowserError, match="多個或非美麗華分頁"):
        browser._reset_restored_page(chrome)

    assert not any(page.navigated for page in pages)
