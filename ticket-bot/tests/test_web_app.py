from __future__ import annotations

import pytest

from ticket_bot.config import AppConfig
from ticket_bot.web import app as web_app


def test_api_theaters_returns_intact_linkou_and_taoyuan_names(tmp_path):
    client = web_app.create_app(str(tmp_path / "config.yaml")).test_client()

    theaters = {item["code"]: item["name"] for item in client.get("/api/theaters").get_json()}

    assert theaters["LK"] == "林口威秀"
    assert theaters["TY"] == "桃園威秀"
    assert all("\ufffd" not in name for name in theaters.values())


def test_extract_takeover_settings_supports_generic_keys():
    settings = web_app._extract_takeover_settings(
        {
            "mode": "takeover",
            "takeover_config": {
                "debug_port": "9333",
                "page_url_substring": "vscinemas.com.tw",
            },
        }
    )

    assert settings["enabled"] is True
    assert settings["mode"] == "takeover"
    assert settings["debug_port"] == 9333
    assert settings["cdp_url"] == "http://127.0.0.1:9333"
    assert settings["page_url_substring"] == "vscinemas.com.tw"


def test_launch_handoff_browser_waits_for_port(monkeypatch):
    launched = {}
    state = {"calls": 0}

    def fake_detect():
        return r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"

    def fake_port_open(port):
        state["calls"] += 1
        return state["calls"] >= 3

    class FakePopen:
        def __init__(self, command, stdout=None, stderr=None, **kwargs):
            launched["kwargs"] = kwargs
            launched["command"] = command

    monkeypatch.setattr(web_app, "_detect_chrome_executable", fake_detect)
    monkeypatch.setattr(web_app, "_is_local_port_open", fake_port_open)
    monkeypatch.setattr(web_app, "_chrome_process_running", lambda: False)
    monkeypatch.setattr(web_app.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(web_app.time, "sleep", lambda *_: None)

    ok, message = web_app._launch_handoff_browser(9222)

    assert ok is True
    assert "接手 Chrome 已開啟" in message
    assert launched["command"][1] == "--remote-debugging-port=9222"
    assert launched["command"][2].startswith("--user-data-dir=")
    assert launched["command"][-1] == "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx"


def test_launch_handoff_browser_reports_missing_browser(monkeypatch):
    monkeypatch.setattr(web_app, "_detect_chrome_executable", lambda: "")
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: False)
    monkeypatch.setattr(web_app, "_chrome_process_running", lambda: False)

    ok, message = web_app._launch_handoff_browser(9222)

    assert ok is False
    assert "找不到 Chrome/Edge" in message


def test_api_takeover_showtimes_returns_monkeypatched_results(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: True)
    monkeypatch.setattr(
        web_app,
        "_fetch_takeover_showtimes",
        lambda *, debug_port, page_url_substring: [
            {
                "option_id": "0",
                "value": "16:40",
                "text": "16:40",
                "selected": True,
            },
            {
                "option_id": "1",
                "value": "18:20",
                "text": "18:20",
                "selected": False,
            },
        ],
    )

    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    response = client.post(
        "/api/takeover/showtimes",
        json={
            "debug_port": 9222,
            "page_url_substring": "vscinemas.com.tw",
        },
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["debug_port"] == 9222
    assert payload["page_url_substring"] == "vscinemas.com.tw"
    assert payload["showtimes"][0]["text"] == "16:40"
    assert payload["showtimes"][0]["selected"] is True


def test_api_start_rejects_missing_takeover_listener(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "load_config", lambda path: AppConfig())
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: False)

    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    response = client.post(
        "/api/start",
        json={
            "mode": "takeover",
            "takeover": True,
            "takeover_config": {"enabled": True, "debug_port": 9444},
        },
    )

    assert response.status_code == 400
    assert "接手 Chrome 尚未就緒" in response.get_json()["error"]


def test_api_start_applies_takeover_settings(monkeypatch, tmp_path):
    captured = {"notifications": []}

    async def fake_send_discord(**kwargs):
        captured["notifications"].append(kwargs)
        return True

    class DummyTakeoverV3:
        def __init__(self, cfg, event, session=None):
            captured["cfg"] = cfg
            captured["event"] = event
            captured["session"] = session
            self._status_callback = None

        def set_status_callback(self, callback):
            self._status_callback = callback

        async def run(self):
            return True

        async def watch(self, interval=5.0):
            return True

        async def close(self):
            return None

        def request_stop(self):
            return None

    class ImmediateThread:
        def __init__(self, target=None, daemon=None):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr(web_app, "load_config", lambda path: AppConfig())
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: True)
    monkeypatch.setattr(web_app.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.VieShowTakeoverV3", DummyTakeoverV3)

    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    response = client.post(
        "/api/start",
        json={
            "mode": "takeover",
            "takeover": True,
            "takeover_config": {
                "enabled": True,
                "debug_port": 9444,
                "page_url_substring": "vscinemas.com.tw",
                "selected_showtime_option_id": "0",
                "selected_showtime_value": "16:40",
            },
            "movie_keyword": "Test Movie",
            "showtime_keyword": "19:30",
            "sale_time_date": "2026-04-11",
            "sale_time_time": "12:00",
            "ticket_count": 2,
            "ticket_type": "full",
            "seat_preference": "center",
            "discord_webhook_url": "https://discord.com/api/webhooks/test",
        },
    )

    assert response.status_code == 200
    assert response.get_json()["mode"] == "takeover"
    assert captured["cfg"].browser.takeover_from_current_page is True
    assert captured["cfg"].browser.attach_cdp_url == "http://127.0.0.1:9444"
    assert captured["cfg"].browser.attach_page_url_substring == "vscinemas.com.tw"
    assert captured["cfg"].vieshow.takeover.enabled is True
    assert captured["cfg"].vieshow.takeover.debug_port == 9444
    assert captured["cfg"].vieshow.takeover.cdp_url == "http://127.0.0.1:9444"
    assert captured["cfg"].vieshow.takeover_mode is True
    assert captured["cfg"].vieshow.attach_cdp_url == "http://127.0.0.1:9444"
    assert captured["cfg"].vieshow.attach_page_url_substring == "vscinemas.com.tw"
    assert captured["cfg"].vieshow.showtime_keyword == "16:40"
    assert captured["event"].name == "Test Movie"
    assert captured["event"].sale_time == "2026-04-11 12:00:00"
    assert captured["event"].presale_code == "0"
    assert captured["event"].date_keyword == "16:40"
    assert captured["session"].name == "web-ui"
    assert len(captured["notifications"]) == 1
    assert captured["notifications"][0]["platform"] == "vieshow"
    status = client.get("/api/status").get_json()
    assert status["discord_configured"] is True
    assert status["discord_notification_sent"] is True


def test_api_configure_discord_sends_test_without_exposing_url(monkeypatch, tmp_path):
    calls = []

    async def fake_send_discord(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_persist_discord_webhook_url", lambda *args: None)
    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    response = client.post(
        "/api/notifications/discord",
        json={"webhook_url": "https://discord.com/api/webhooks/test"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"status": "configured", "test_sent": True, "persistent": True}
    assert len(calls) == 1
    status = client.get("/api/status").get_json()
    assert status["discord_configured"] is True
    assert "webhook_url" not in status


def test_api_configure_discord_rejects_non_discord_url(tmp_path):
    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    response = client.post(
        "/api/notifications/discord",
        json={"webhook_url": "https://example.com/hook"},
    )

    assert response.status_code == 400


def test_discord_configured_after_start_is_used_for_success_notification(monkeypatch, tmp_path):
    notifications = []
    worker_targets = []

    async def fake_send_discord(**kwargs):
        notifications.append(kwargs)
        return True

    class DummyTakeoverV3:
        def __init__(self, cfg, event, session=None):
            self._status_callback = None

        def set_status_callback(self, callback):
            self._status_callback = callback

        async def run(self):
            return True

        async def close(self):
            return None

    class DeferredThread:
        def __init__(self, target=None, daemon=None):
            worker_targets.append(target)

        def start(self):
            return None

    monkeypatch.setattr(web_app, "load_config", lambda path: AppConfig())
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: True)
    monkeypatch.setattr(web_app.threading, "Thread", DeferredThread)
    monkeypatch.setattr(web_app, "send_discord", fake_send_discord)
    monkeypatch.setattr(web_app, "_persist_discord_webhook_url", lambda *args: None)
    monkeypatch.setattr("ticket_bot.vieshow_takeover_v3.VieShowTakeoverV3", DummyTakeoverV3)

    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    started = client.post(
        "/api/start",
        json={
            "mode": "takeover",
            "takeover": True,
            "takeover_config": {"enabled": True, "debug_port": 9222},
            "movie_keyword": "Late webhook test",
            "selected_showtime_value": "14:30",
            "ticket_count": 2,
        },
    )
    assert started.status_code == 200

    configured = client.post(
        "/api/notifications/discord",
        json={"webhook_url": "https://discord.com/api/webhooks/late"},
    )
    assert configured.status_code == 200
    assert len(notifications) == 1

    worker_targets[0]()

    assert len(notifications) == 2
    assert notifications[1]["event_name"] == "Late webhook test"
    assert app.bot_state["discord_notification_sent"] is True


def test_persist_discord_webhook_replaces_existing_value(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=value\nDISCORD_WEBHOOK_URL=old\n", encoding="utf-8")

    web_app._persist_discord_webhook_url(
        "https://discord.com/api/webhooks/new",
        env_path,
    )

    assert env_path.read_text(encoding="utf-8") == (
        "OTHER=value\nDISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/new\n"
    )


def test_create_app_loads_persisted_discord_webhook(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/persisted\n",
        encoding="utf-8",
    )

    app = web_app.create_app(str(config_path))

    assert app.test_client().get("/api/status").get_json()["discord_configured"] is True


def test_api_launch_handoff_browser_ready(monkeypatch, tmp_path):
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: True)

    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()

    response = client.post("/api/launch-handoff-browser", json={"attach_debug_port": 9222})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "ready"


def test_saved_cases_roundtrip_excludes_debug_port(tmp_path, monkeypatch):
    # Saving a case reads the task's Chrome; never touch a real browser here.
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: False)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    client = web_app.create_app(str(config_path)).test_client()

    assert client.get("/api/cases").get_json() == {"cases": []}
    response = client.post("/api/cases", json={
        "name": "15:50 · 4 張全票",
        "settings": {"ticket_count": "4", "ticket_type": "full", "sale_time_enabled": True,
                     "sale_time_date": "2026-11-17", "sale_time_time": "12:00",
                     "attach_debug_port": "9300", "ishow_password": "PRIVATE_SENTINEL"},
        "selected_showtime_option_id": "0",
        "selected_showtime_value": "15:50",
        "showtime_text": "15:50",
    })
    assert response.status_code == 201
    case = response.get_json()["case"]
    assert case["name"] == "15:50 · 4 張全票"
    assert case["selected_showtime_option_id"] == "0"
    assert "attach_debug_port" not in case["settings"]
    assert "ishow_password" not in case["settings"]
    assert "PRIVATE_SENTINEL" not in (tmp_path / "vieshow.cases.local.json").read_text(encoding="utf-8")

    listed = client.get("/api/cases?job=default").get_json()["cases"]
    assert [item["id"] for item in listed] == [case["id"]]
    assert client.delete(f"/api/cases/{case['id']}").status_code == 200
    assert client.get("/api/cases").get_json() == {"cases": []}
    assert client.delete(f"/api/cases/{case['id']}").status_code == 404


def test_saved_case_rejects_nested_values(tmp_path, monkeypatch):
    monkeypatch.setattr(web_app, "_is_local_port_open", lambda port: False)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    client = web_app.create_app(str(config_path)).test_client()
    response = client.post("/api/cases", json={"settings": {"ticket_count": {"bad": 1}}})
    assert response.status_code == 400


def test_showtime_page_url_accepts_special_screening_sites():
    from ticket_bot.web.browser import is_showtime_page_url

    assert is_showtime_page_url("https://www.vscinemas.com.tw/vsTicketingSP3/ticketing/ticket.aspx?cinema=34|TX&movie=HO00018250")
    assert is_showtime_page_url("https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=1|TP&movie=HO1")
    assert not is_showtime_page_url("https://www.vscinemas.com.tw/vsTicketingSP3/ticketing/ticket.aspx")  # no movie
    assert not is_showtime_page_url("https://evil.example/vsTicketingSP3/ticketing/ticket.aspx?movie=1")
    assert not is_showtime_page_url("https://www.vscinemas.com.tw/vsTicketing/../x/ticketing/ticket.aspx?movie=1")


def test_ticket_page_url_and_identity():
    from ticket_bot.web.browser import is_ticket_page_url, ticket_page_key

    url = "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on&cinemacode=1&txtSessionId=1889380"
    assert is_ticket_page_url(url)
    assert is_ticket_page_url("https://sales.vscinemas.com.tw/VieShowTicketD4/?cinemacode=34&txtSessionId=77")
    assert not is_ticket_page_url("https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats")
    assert not is_ticket_page_url("https://evil.example/VieShowTicketT2/?txtSessionId=1")
    # Same showtime, other params in another order: same identity.
    assert ticket_page_key(url) == ticket_page_key(
        "https://sales.vscinemas.com.tw/VieShowTicketT2/?txtSessionId=1889380&cinemacode=1")
    assert ticket_page_key(url) != ticket_page_key(url.replace("1889380", "1889381"))


def test_ticket_page_case_is_saved_once(tmp_path):
    from ticket_bot.web.storage import CaseStore

    store = CaseStore(tmp_path / "cases.json")
    data = {"ticket_url": "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on&cinemacode=1&txtSessionId=1889380",
            "settings": {"ticket_count": "2", "ticket_type": "full", "attach_debug_port": 9400, "ishow_password": "x"},
            "showtime_text": "11/24 20:50", "movie_title": "(數位)黑球", "cinema_name": "台北信義威秀影城",
            "page_url": "https://www.vscinemas.com.tw/vsTicketing/ticketing/ticket.aspx?cinema=1|TP&movie=HO00018075"}
    case, created = store.save_ticket_page(data)
    assert created is True
    assert case["name"] == "(數位)黑球 · 11/24 20:50 · 2 張 · 票種頁直達"
    assert case["settings"] == {"ticket_count": "2", "ticket_type": "full"}  # no port, no secrets
    again, created_again = store.save_ticket_page({**data, "ticket_url": data["ticket_url"] + "&x=1"})
    assert created_again is False and again["id"] == case["id"]
    assert len(store.list()) == 1
    with pytest.raises(ValueError):
        store.save_ticket_page({"ticket_url": "https://example.com/?txtSessionId=1"})


def test_navigate_accepts_ticket_pages_but_nothing_else(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(web_app.browser, "_navigate_handoff_browser",
                        lambda port, url, flt, port_open=None: (sent.append(url) or True, url))
    app = web_app.create_app(str(tmp_path / "config.yaml"))
    client = app.test_client()
    ok = client.post("/api/navigate", json={"url": "https://sales.vscinemas.com.tw/VieShowTicketT2/?agree=on&cinemacode=1&txtSessionId=9"})
    assert ok.status_code == 200 and sent
    bad = client.post("/api/navigate", json={"url": "https://sales.vscinemas.com.tw/VieShowTicketT2/Home/SelectSeats"})
    assert bad.status_code == 400


def test_mac_chrome_is_found_in_applications(monkeypatch, tmp_path):
    from ticket_bot.web import browser

    app_root = tmp_path / "Applications"
    chrome = app_root / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("")
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.delenv("BROWSER_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CHROME_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(browser, "_mac_browser_candidates", lambda: browser.MAC_BROWSER_APPS and [
        str(app_root / app / "Contents" / "MacOS" / binary) for app, binary in browser.MAC_BROWSER_APPS])
    monkeypatch.setattr(browser.shutil, "which", lambda _name: None)
    assert browser._detect_chrome_executable() == str(chrome)


def test_mac_candidates_cover_system_and_user_applications(tmp_path):
    from ticket_bot.web import browser

    found = browser._mac_browser_candidates(home=tmp_path)
    assert "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" in [p.replace("\\", "/") for p in found]
    assert str(tmp_path / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome") in found


def test_profiles_live_in_application_support_on_mac(monkeypatch, tmp_path):
    from ticket_bot.web import browser

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.Path, "home", classmethod(lambda cls: tmp_path))
    path = browser._chrome_user_data_dir("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    assert path == tmp_path / "Library" / "Application Support" / "ticket-bot" / "chrome-debug-profile"
    edge = browser._chrome_user_data_dir("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
    assert edge.name == "edge-debug-profile"


def test_windows_profile_location_is_unchanged(monkeypatch, tmp_path):
    from ticket_bot.web import browser

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = browser._chrome_user_data_dir(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    assert path == tmp_path / "ticket-bot" / "chrome-debug-profile"
