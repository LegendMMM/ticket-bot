import concurrent.futures

import pytest

from ticket_bot.web import app as app_module


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_is_local_port_open", lambda port: False)
    return app_module.create_app(str(tmp_path / "config.yaml"))


def test_create_persist_and_isolate_settings(app):
    client = app.test_client()
    first = client.post("/api/jobs", json={}).get_json()
    second = client.post("/api/jobs", json={"name": "第二場"}).get_json()
    assert first["debug_port"] != second["debug_port"]
    one, two = first["id"], second["id"]
    client.put(f"/api/settings?job={one}", json={"ticket_count": "3", "attach_debug_port": 9222, "ishow_password": "secret"})
    settings = client.get(f"/api/settings?job={one}").get_json()["settings"]
    assert settings["ticket_count"] == "3"
    assert settings["attach_debug_port"] == first["debug_port"]
    assert "ishow_password" not in settings
    assert "ticket_count" not in client.get(f"/api/settings?job={two}").get_json()["settings"]
    restored = app_module.create_app(app.config["TICKET_BOT_CONFIG_PATH"])
    jobs = restored.test_client().get("/api/jobs").get_json()["jobs"]
    assert {j["id"] for j in jobs} == {"default", one, two}
    assert not any(j["running"] for j in jobs)


def test_unknown_task_fails_closed(app):
    client = app.test_client()
    assert client.get("/api/status?job=missing").status_code == 400
    assert client.post("/api/stop?job=missing").status_code == 400
    assert client.get("/?job=missing").status_code == 400


def test_default_cannot_use_other_task_port(app):
    client = app.test_client()
    job = client.post("/api/jobs", json={}).get_json()
    response = client.put("/api/settings", json={"attach_debug_port": job["debug_port"]})
    assert response.status_code == 400


def test_create_is_atomic_under_concurrency(app):
    registry = app.extensions["vieshow_jobs"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = list(pool.map(lambda _: registry.create(), range(4)))
    assert len({j.id for j in jobs}) == 4
    assert len({j.debug_port for j in jobs}) == 4


def test_task_launch_uses_owned_profile_and_port(app, monkeypatch):
    client = app.test_client()
    job = client.post("/api/jobs", json={}).get_json()
    calls = []

    def launch(port, **kwargs):
        calls.append((port, kwargs["profile_id"]))
        return True, "ready"

    monkeypatch.setattr(app_module.browser, "_launch_handoff_browser", launch)
    response = client.post(f'/api/launch-handoff-browser?job={job["id"]}', json={"debug_port": 9222})
    assert response.status_code == 200
    assert calls == [(job["debug_port"], job["id"])]


def test_tasks_start_stop_independently(app, monkeypatch):
    client = app.test_client()
    one = client.post("/api/jobs", json={}).get_json()
    two = client.post("/api/jobs", json={}).get_json()
    monkeypatch.setattr(app_module, "_is_local_port_open", lambda port: True)
    registry = app.extensions["vieshow_jobs"]
    captured = []

    for entry in (one, two):
        controller = registry.get(entry["id"]).controller

        def start(spec, webhook, controller=controller):
            captured.append(spec)
            controller.state.update(running=True, status="running")
            return "test-run"

        monkeypatch.setattr(controller, "start", start)
    for entry in (one, two):
        result = client.post(f'/api/start?job={entry["id"]}', json={"mode": "takeover", "takeover_config": {"cdp_url": "http://127.0.0.1:9222"}})
        assert result.status_code == 200
    assert [s.config.vieshow.takeover.debug_port for s in captured] == [one["debug_port"], two["debug_port"]]
    assert captured[0].config.vieshow.takeover.cdp_url != captured[1].config.vieshow.takeover.cdp_url
    client.post(f'/api/stop?job={one["id"]}')
    assert client.get(f'/api/status?job={two["id"]}').get_json()["status"] == "running"
    assert "搶票任務" in captured[0].event.name


def test_new_task_disallows_legacy_mode(app):
    client = app.test_client()
    job = client.post("/api/jobs", json={}).get_json()
    assert client.post(f'/api/start?job={job["id"]}', json={"mode": "watch"}).status_code == 400


def test_job_snapshot_reports_phase_and_browser_state(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_is_local_port_open", lambda port: port == 9222)
    app = app_module.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()
    client.post("/api/jobs", json={})
    app.extensions["vieshow"].add_log("State: seat_selection")
    jobs = {j["id"]: j for j in client.get("/api/jobs").get_json()["jobs"]}
    assert jobs["default"]["browser_open"] is True
    assert jobs["default"]["phase"] == "seat_selection"
    assert jobs["default"]["last_log"].endswith("State: seat_selection")
    other = next(j for j in jobs.values() if j["id"] != "default")
    assert other["browser_open"] is False


def test_focus_browser_uses_the_task_port(app, monkeypatch):
    client = app.test_client()
    job = client.post("/api/jobs", json={}).get_json()
    calls = []

    def fake_focus(port, page_filter, *, port_open=None):
        calls.append((port, page_filter))
        return True, f"已切換到 Chrome {port}", {"url": "https://www.vscinemas.com.tw/x", "title": "威秀"}

    monkeypatch.setattr(app_module.browser, "_focus_handoff_browser", fake_focus)
    data = client.post(f"/api/focus-browser?job={job['id']}").get_json()
    assert data["status"] == "focused" and data["debug_port"] == job["debug_port"]
    client.post("/api/focus-browser")
    assert calls == [(job["debug_port"], "vscinemas.com.tw"), (9222, "vscinemas.com.tw")]


def test_focus_browser_reports_closed_chrome(app):
    response = app.test_client().post("/api/focus-browser")
    assert response.status_code == 409
    assert "還沒開啟" in response.get_json()["error"]


def test_focus_target_raises_window_and_keeps_maximized(monkeypatch):
    import asyncio
    from ticket_bot.web import browser as browser_module

    sent = []

    class FakeEngine:
        def __init__(self, **kwargs):
            pass

        async def connect(self, cdp_url, page_url_substring):
            sent.append(("connect", cdp_url, page_url_substring))
            return type("T", (), {"url": "https://www.vscinemas.com.tw/a", "title": "威秀"})()

        async def _send(self, method, params=None):
            sent.append((method, params or {}))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 7, "bounds": {"windowState": "maximized"}}
            return {}

        async def close(self):
            sent.append(("close",))

    async def no_sleep(_):
        return None

    monkeypatch.setattr("ticket_bot.browser.cdp_takeover.CDPTakeoverEngine", FakeEngine)
    monkeypatch.setattr(browser_module.asyncio, "sleep", no_sleep)
    info = asyncio.run(browser_module._focus_target(9400, "vscinemas.com.tw"))
    assert info["title"] == "威秀"
    states = [p["bounds"]["windowState"] for m, *rest in sent if m == "Browser.setWindowBounds" for p in rest]
    assert states == ["minimized", "maximized"]
    assert ("Page.bringToFront", {}) in sent and sent[-1] == ("close",)


def test_rename_and_remove_task_persist(app):
    client = app.test_client()
    job = client.post("/api/jobs", json={}).get_json()
    renamed = client.patch(f"/api/jobs/{job['id']}", json={"name": "  IMAX 首映  "}).get_json()
    assert renamed["name"] == "IMAX 首映"
    restored = app_module.create_app(app.config["TICKET_BOT_CONFIG_PATH"]).test_client()
    assert {j["name"] for j in restored.get("/api/jobs").get_json()["jobs"]} == {"主要任務", "IMAX 首映"}
    assert client.delete(f"/api/jobs/{job['id']}").get_json() == {"deleted": job["id"]}
    assert [j["id"] for j in client.get("/api/jobs").get_json()["jobs"]] == ["default"]
    restored = app_module.create_app(app.config["TICKET_BOT_CONFIG_PATH"]).test_client()
    assert [j["id"] for j in restored.get("/api/jobs").get_json()["jobs"]] == ["default"]


def test_default_task_cannot_be_renamed_or_removed(app):
    client = app.test_client()
    assert client.patch("/api/jobs/default", json={"name": "x"}).status_code == 400
    assert client.delete("/api/jobs/default").status_code == 400
    job = client.post("/api/jobs", json={}).get_json()
    assert client.patch(f"/api/jobs/{job['id']}", json={"name": "   "}).status_code == 400


def test_running_task_cannot_be_removed(app):
    client = app.test_client()
    job = client.post("/api/jobs", json={}).get_json()
    registry = app.extensions["vieshow_jobs"]
    registry.get(job["id"]).controller.state["running"] = True
    response = client.delete(f"/api/jobs/{job['id']}")
    assert response.status_code == 400 and "執行中" in response.get_json()["error"]


def test_job_summary_describes_what_the_task_buys(app):
    client = app.test_client()
    client.put("/api/settings", json={"settings": {
        "selected_showtime_value": "15:50", "ticket_count": "4", "ticket_type": "full",
        "sale_time_enabled": True, "sale_time_date": "2026-12-01", "sale_time_time": "12:00"}})
    default = client.get("/api/jobs").get_json()["jobs"][0]
    assert default["summary"] == {"showtime": "15:50", "ticket_count": "4", "ticket_type": "full", "sale_at": "2026-12-01 12:00"}
    client.put("/api/settings", json={"settings": {"sale_time_enabled": False}})
    assert client.get("/api/jobs").get_json()["jobs"][0]["summary"]["sale_at"] == ""


def test_reset_returns_chrome_to_the_showtime_page(app, monkeypatch):
    client = app.test_client()
    controller = app.extensions["vieshow"]
    controller.state.update(status="success", phase="success",
                            showtime_url="https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=12|QS&movie=HO1")
    calls = []

    def fake_navigate(port, url, page_filter, *, port_open=None):
        calls.append((port, url))
        return True, url

    monkeypatch.setattr(app_module.browser, "_navigate_handoff_browser", fake_navigate)
    data = client.post("/api/reset", json={"return_to_showtimes": True}).get_json()
    assert data["navigated"].endswith("movie=HO1") and calls == [(9222, data["navigated"])]
    assert client.get("/api/status").get_json()["status"] == "idle"


def test_reset_refuses_a_running_task(app):
    app.extensions["vieshow"].state["running"] = True
    response = app.test_client().post("/api/reset", json={})
    assert response.status_code == 409


def test_navigate_only_goes_to_vieshow(monkeypatch):
    from ticket_bot.web import browser as browser_module

    seen = []

    async def fake_target(port, page_filter, url):
        seen.append(url)

    monkeypatch.setattr(browser_module, "_navigate_target", fake_target)
    ok, url = browser_module._navigate_handoff_browser(9222, "https://evil.example/x", port_open=lambda port: True)
    assert ok and seen == [browser_module.VIESHOW_TICKET_HOME]
    ok, message = browser_module._navigate_handoff_browser(9222, browser_module.VIESHOW_TICKET_HOME, port_open=lambda port: False)
    assert not ok and "沒有開啟" in message


SHOWTIME_PAGE = "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=6|KS&movie=HO00018209"


def test_saving_a_case_remembers_the_movie_page(app, monkeypatch):
    monkeypatch.setattr(app_module.browser, "_current_booking_page", lambda port, page_filter, *, port_open=None: {
        "url": SHOWTIME_PAGE, "movie_title": "(搶先特別場 國)戴帽子的貓", "cinema_name": "高雄大遠百威秀影城"})
    case = app.test_client().post("/api/cases", json={
        "name": "15:30 · 1 張全票 · 立即接手", "settings": {"ticket_count": "1"},
        "selected_showtime_value": "15:30"}).get_json()["case"]
    assert case["page_url"] == SHOWTIME_PAGE
    assert case["cinema_name"] == "高雄大遠百威秀影城"
    assert case["name"] == "(搶先特別場 國)戴帽子的貓 · 15:30 · 1 張全票 · 立即接手"


def test_case_falls_back_to_the_last_showtime_page_when_chrome_is_closed(app, monkeypatch):
    monkeypatch.setattr(app_module.browser, "_current_booking_page", lambda *a, **k: {})
    app.extensions["vieshow"].state["showtime_url"] = SHOWTIME_PAGE
    case = app.test_client().post("/api/cases", json={"name": "x", "settings": {}}).get_json()["case"]
    assert case["page_url"] == SHOWTIME_PAGE and case["movie_title"] == ""


def test_case_never_stores_a_non_vieshow_page(app, monkeypatch):
    monkeypatch.setattr(app_module.browser, "_current_booking_page", lambda *a, **k: {"url": "https://evil.example/x"})
    case = app.test_client().post("/api/cases", json={"name": "x", "settings": {},
                                                      "page_url": "https://evil.example/ticket.aspx?movie=1"}).get_json()["case"]
    assert case["page_url"] == ""


def test_navigate_sends_chrome_to_a_case_page(app, monkeypatch):
    calls = []

    def fake_navigate(port, url, page_filter, *, port_open=None):
        calls.append((port, url))
        return True, url

    monkeypatch.setattr(app_module.browser, "_navigate_handoff_browser", fake_navigate)
    client = app.test_client()
    assert client.post("/api/navigate", json={"url": SHOWTIME_PAGE}).get_json()["url"] == SHOWTIME_PAGE
    assert calls == [(9222, SHOWTIME_PAGE)]
    assert client.post("/api/navigate", json={"url": "https://evil.example/"}).status_code == 400
    app.extensions["vieshow"].state["running"] = True
    assert client.post("/api/navigate", json={"url": SHOWTIME_PAGE}).status_code == 409
    assert len(calls) == 1


def test_up_to_twelve_tasks_with_distinct_ports(app):
    from ticket_bot.web.jobs import MAX_JOBS

    client = app.test_client()
    created = [client.post("/api/jobs", json={}).get_json() for _ in range(MAX_JOBS - 1)]
    assert MAX_JOBS == 12
    assert len({job["debug_port"] for job in created}) == MAX_JOBS - 1
    assert len(client.get("/api/jobs").get_json()["jobs"]) == 12
    response = client.post("/api/jobs", json={})
    assert response.status_code == 400 and "12" in response.get_json()["error"]
