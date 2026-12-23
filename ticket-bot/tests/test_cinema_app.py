"""影城搶票派遣板（威秀＋秀泰＋美麗華）— 不連線真實網站、不開 Chrome、不碰真實設定。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cinema_app import app as cinema  # noqa: E402
from ticket_bot.web import app as vieshow_app  # noqa: E402

WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdef"


def _app(tmp_path, monkeypatch, port_open=lambda port: False, **options):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(vieshow_app, "_is_local_port_open", lambda port: False)
    (tmp_path / "showtimes").mkdir(exist_ok=True)
    app = cinema.create_app(tmp_path / "config.yaml", tmp_path / "showtimes" / "config.yaml",
                            tmp_path / "miramar" / "config.json", port_open=port_open, **options)
    app.testing = True
    return app


def _bots(app) -> dict:
    return {bot.key: bot for bot in app.extensions["cinema_bots"]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    return _app(tmp_path, monkeypatch).test_client()


def test_one_page_serves_the_console_for_every_cinema(client):
    page = client.get("/").get_data(as_text=True)
    assert "影城搶票" in page and 'id="dlg-new"' in page
    # 主畫面是派遣板，單一 bot 的設定與紀錄是第二層
    assert 'data-view="board"' in page and 'id="board-groups"' in page and 'id="btn-dispatch"' in page
    assert 'id="detail"' in page and 'id="btn-back"' in page
    # 每隻 BOT 的資料隨頁面送出；派出對話框每家一顆按鈕
    assert 'id="bots-meta"' in page and all(f'value="{key}"' in page for key in "vsm")
    # 頁面只有通用面板與放各家畫面的容器；威秀、秀泰自己的欄位不寫在派遣板裡
    assert 'id="panel-host"' in page and 'id="panel-advanced"' in page and 'id="settings-schema"' in page
    assert 'id="s_seat_selection_mode"' not in page and 'id="saved_case"' not in page and "only-v" not in page
    for asset in ("/static/console.js", "/static/cinema.css", "/v/static/console.css"):
        assert client.get(asset).status_code == 200


def test_bots_describe_themselves(client):
    bots = client.get("/api/bots").get_json()["bots"]
    assert [(bot["key"], bot["label"], bot["panel"]) for bot in bots] == [
        ("v", "威秀", "custom"), ("s", "秀泰", "custom"), ("m", "美麗華", "schema")]
    assert [bot.get("panel_script") for bot in bots] == ["/v/static/dispatch_panel.js", "/s/static/dispatch_panel.js", None]
    assert bots[0]["panel_data"]["timing_knobs"] and bots[0]["panel_data"]["theaters"]
    assert all(bot["texts"]["done"] and bot["texts"]["alert_title"] for bot in bots)
    assert bots[2]["fields"] and bots[2]["steps"][-1] == "付款頁"


def test_each_cinema_serves_its_own_settings_panel(client):
    """威秀、秀泰的設定畫面放在各自的資料夾，派遣板照 panel_script 載入。"""
    console = client.get("/static/console.js").get_data(as_text=True)
    assert "CinemaPanels" in console
    for word in ("saved_case", "s_seat_selection_mode", "showtimes_job_", "ishow", "/v/", "/s/"):
        assert word not in console, f"派遣板前端不該寫死影城的東西：{word}"
    ids = {"v": ('id="saved_case"', 'id="showtime"', 'id="attach_debug_port"', 'id="timing-knobs"'),
           "s": ('id="s_seat_selection_mode"', 'id="s_showtime"', 'id="btn-s-clear-reservations"')}
    seen = {}
    for bot in client.get("/api/bots").get_json()["bots"]:
        if bot["panel"] != "custom":
            continue
        script = client.get(bot["panel_script"])
        assert script.status_code == 200 and "javascript" in script.content_type
        assert "CinemaPanels.define(" in script.get_data(as_text=True)
        page = client.get(bot["panel_script"].replace(".js", ".html"))
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert 'data-slot="main"' in html and 'data-slot="advanced"' in html
        assert all(item in html for item in ids[bot["key"]])
        seen[bot["key"]] = set(re.findall(r'\bid="([^"]+)"', html))
    shell = set(re.findall(r'\bid="([^"]+)"', client.get("/").get_data(as_text=True)))
    assert seen["v"] and seen["s"] and shell
    assert not seen["v"] & seen["s"] and not (seen["v"] | seen["s"]) & shell      # id 不能撞名


def test_vieshow_theater_list_keeps_linkou_and_taoyuan_names(client):
    theaters = client.get("/v/api/theaters").get_json()
    names = {item["code"]: item["name"] for item in theaters}
    assert names["LK"] == "林口威秀"
    assert names["TY"] == "桃園威秀"
    board = {bot["key"]: bot for bot in client.get("/api/bots").get_json()["bots"]}
    assert board["v"]["panel_data"]["theaters"]["LK"] == "林口威秀"
    assert board["v"]["panel_data"]["theaters"]["TY"] == "桃園威秀"


def test_showtimes_start_creates_missing_config_instead_of_failing(client, monkeypatch):
    from showtimes_bot import web_app as showtimes_web

    monkeypatch.setattr(showtimes_web, "_is_local_port_open", lambda _port: False)
    response = client.post("/api/bots/s/jobs/default/start", json={"ticket_count": 1})
    assert response.status_code == 400
    assert "Config not found" not in response.get_json()["error"]
    assert "9333" in response.get_json()["error"]


def test_task_list_merges_every_cinema(client):
    jobs = client.get("/api/jobs").get_json()["jobs"]
    assert [(job["uid"], job["platform"]) for job in jobs] == [("v:default", "v"), ("s:default", "s"), ("m:default", "m")]
    assert all(job["status"] == "idle" and not job["running"] and not job["browser_open"] for job in jobs)

    created = {key: client.post(f"/api/bots/{key}/jobs", json={"name": name}) for key, name in
               (("v", ""), ("s", "特別場"), ("m", ""))}
    assert all(response.status_code == 201 for response in created.values())
    created = {key: response.get_json() for key, response in created.items()}
    uids = [job["uid"] for job in client.get("/api/jobs").get_json()["jobs"]]
    assert uids == ["v:default", created["v"]["uid"], "s:default", created["s"]["uid"], "m:default", created["m"]["uid"]]
    assert created["s"]["name"] == "特別場" and created["m"]["name"]
    assert len({job["debug_port"] for job in created.values()}) == 3


def test_each_cinema_api_is_reachable_under_its_prefix(client):
    assert client.get("/v/api/status?job=default").get_json()["status"] == "idle"
    assert client.get("/s/api/status").get_json()["status"] == "idle"
    job = client.post("/s/api/jobs", json={"name": "二號"}).get_json()["job"]
    assert client.get(f"/s/jobs/{job['id']}/api/status").get_json()["running"] is False
    assert client.put("/v/api/settings?job=default", json={"settings": {"ticket_count": "3"}}).status_code == 200
    assert client.get("/v/api/settings?job=default").get_json()["settings"]["ticket_count"] == "3"
    assert client.post("/s/api/stop").status_code == 400  # nothing running; the route itself is wired


def test_every_bot_is_driven_through_the_same_routes(client):
    for key in "vsm":
        status = client.get(f"/api/bots/{key}/jobs/default/status").get_json()
        assert status["status"] == "idle" and status["logs"] == [] and status["step"] == -1
        assert client.post(f"/api/bots/{key}/jobs/default/stop").status_code == 400       # nothing running
        assert client.get(f"/api/bots/{key}/jobs/nope/status").status_code == 404
        assert client.post(f"/api/bots/{key}/jobs/default/dance").status_code == 404
    assert client.get("/api/bots/x/jobs/default/status").status_code == 404

    # 威秀：改名與收回都走合約
    job = client.post("/api/bots/v/jobs", json={}).get_json()
    assert client.patch(f"/api/bots/v/jobs/{job['id']}", json={"name": "午夜場"}).status_code == 200
    assert "午夜場" in [item["name"] for item in client.get("/api/jobs").get_json()["jobs"]]
    assert client.delete(f"/api/bots/v/jobs/{job['id']}").get_json() == {"status": "deleted"}
    assert client.delete("/api/bots/v/jobs/default").status_code >= 400
    # 做不到的事會明講，不會假裝成功
    assert client.patch("/api/bots/s/jobs/default", json={"name": ""}).status_code == 400
    assert client.patch("/api/bots/s/jobs/default", json={"name": "欣欣主力"}).status_code == 200
    assert "欣欣主力" in [item["name"] for item in client.get("/api/jobs").get_json()["jobs"]]
    assert client.delete("/api/bots/m/jobs/default").status_code == 400
    assert client.patch("/api/bots/m/jobs/default", json={"name": "x"}).status_code == 400
    # 美麗華：自己派出的任務可以改名、收回
    extra = client.post("/api/bots/m/jobs", json={"name": "特別場"}).get_json()
    assert client.patch(f"/api/bots/m/jobs/{extra['id']}", json={"name": "晚場"}).status_code == 200
    listed = {item["uid"]: item for item in client.get("/api/jobs").get_json()["jobs"]}
    assert listed[extra["uid"]]["name"] == "晚場" and listed[extra["uid"]]["removable"] and listed[extra["uid"]]["renamable"]
    assert client.delete(f"/api/bots/m/jobs/{extra['id']}").get_json() == {"status": "deleted"}
    assert extra["uid"] not in [item["uid"] for item in client.get("/api/jobs").get_json()["jobs"]]
    assert client.get("/api/bots/v/jobs/default/settings").status_code == 404        # 威秀用自己的設定畫面


def test_miramar_is_configured_through_the_generic_panel(client):
    settings = client.get("/api/bots/m/jobs/default/settings").get_json()["settings"]
    assert settings["target_mode"] == "url" and settings["ticket_type"] == "活動票" and settings["sale_time"] == ""
    refused = client.post("/api/bots/m/jobs/default/start", json={"settings": {**settings, "target_url": "https://example.com"}})
    assert refused.status_code == 400 and "官方" in refused.get_json()["error"]
    assert client.get("/api/jobs").get_json()["jobs"][2]["running"] is False
    assert client.post("/api/bots/m/jobs/default/actions/release").status_code == 200
    assert client.post("/api/bots/m/jobs/default/actions/nope").status_code == 404
    assert client.post("/api/bots/s/jobs/default/actions/release").status_code == 404    # 秀泰沒有這種額外動作


def test_discord_settings_are_shared(client, monkeypatch):
    bots = _bots(client.application)
    showtimes, notifications = bots["s"].app, bots["v"].notifications
    assert client.get("/api/discord").get_json()["configured"] == {"v": False, "s": False, "m": False}

    saved = client.post("/api/discord/preferences", json={"enabled": False, "mention_user_id": "123456789012345678"})
    assert saved.status_code == 200 and saved.get_json()["enabled"] is False
    assert showtimes.bot_state["discord_enabled"] is False
    assert showtimes.bot_state["discord_mention_user_id"] == "123456789012345678"
    env = Path(showtimes.config["SHOWTIMES_ENV_PATH"]).read_text(encoding="utf-8")
    assert "DISCORD_ENABLED=false" in env and "DISCORD_MENTION_USER_ID=123456789012345678" in env
    assert bots["m"].discord()["enabled"] is False
    assert client.post("/api/discord/preferences", json={"enabled": "yes"}).status_code == 400

    client.post("/api/discord/preferences", json={"enabled": True, "mention_user_id": ""})
    assert bots["m"].discord()["enabled"] is True
    sent = []

    async def fake_sender(**kwargs):
        sent.append(kwargs["webhook_url"])
        return True

    monkeypatch.setattr(notifications, "sender", fake_sender)
    assert client.post("/api/discord/webhook", json={"webhook_url": "https://example.com/x"}).status_code == 400
    result = client.post("/api/discord/webhook", json={"webhook_url": WEBHOOK})
    assert result.status_code == 200 and result.get_json()["configured"] == {"v": True, "s": True, "m": True}
    assert sent == [WEBHOOK]  # one test message, not one per cinema
    assert showtimes.bot_state["discord_webhook_url"] == WEBHOOK
    assert WEBHOOK not in result.get_data(as_text=True)


def test_focus_reports_a_closed_chrome_and_unknown_task(client):
    for key, port in (("v", 9222), ("s", 9333), ("m", 9444)):
        closed = client.post(f"/api/bots/{key}/jobs/default/focus")
        assert closed.status_code == 409 and closed.get_json()["debug_port"] == port
        assert client.post(f"/api/bots/{key}/jobs/nope/focus").status_code == 404


def test_health_names_legacy_consoles_still_running(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, port_open=lambda port: port in {5050, 5080})
    data = app.test_client().get("/api/health").get_json()
    assert data["service"] == cinema.SERVICE_NAME and data["legacy_consoles"] == ["秀泰", "美麗華"]


def test_only_this_console_page_may_drive_the_bots(client):
    path = "/api/bots/m/jobs/default/stop"
    assert client.post(path, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post(path, headers={"Origin": "http://localhost"}).status_code == 400    # same origin: reaches the bot
    assert client.get("/api/jobs", headers={"Host": "evil.example"}).status_code == 403    # DNS rebinding


class _BrokenBot:
    key, label, legacy_port, mounts = "x", "壞掉影城", 5999, {}

    def describe(self):
        return {"key": "x", "label": "壞掉影城", "panel": "schema", "texts": {}}

    def jobs(self):
        raise RuntimeError("boom")

    def running(self):
        return False


def test_one_broken_bot_does_not_take_the_board_down(tmp_path, monkeypatch):
    (tmp_path / "showtimes").mkdir()
    monkeypatch.setattr(vieshow_app, "_is_local_port_open", lambda port: False)
    healthy = cinema.default_bots(tmp_path / "config.yaml", tmp_path / "showtimes" / "config.yaml",
                                  tmp_path / "miramar" / "config.json", port_open=lambda port: False)
    app = cinema.create_app(bots=[_BrokenBot(), *healthy], port_open=lambda port: False)
    data = app.test_client().get("/api/jobs").get_json()
    assert [job["uid"] for job in data["jobs"]] == ["v:default", "s:default", "m:default"]
    assert "壞掉影城" in data["warning"]


def test_a_cinema_that_fails_to_load_is_left_out(tmp_path, monkeypatch):
    from miramar_bot import contract as miramar

    def explode(*args, **kwargs):
        raise OSError("profile locked")

    monkeypatch.setattr(miramar, "MiramarBot", explode)
    app = _app(tmp_path, monkeypatch)
    data = app.test_client().get("/api/jobs").get_json()
    assert [job["uid"] for job in data["jobs"]] == ["v:default", "s:default"] and "美麗華" in data["warning"]
    assert app.test_client().get("/").status_code == 200


class _Server:
    stopped = False

    def shutdown(self):
        self.stopped = True


def _run_exit_watch(client, ticks, **kwargs):
    """Drive _exit_when_unused with a fake clock; `ticks` runs before each check."""
    app, server, now = client.application, _Server(), [1000.0]
    steps = iter(ticks)

    def sleep(_seconds):
        step = next(steps, None)
        if step is None:
            raise TimeoutError("still running")
        now[0] += 2
        step(now[0])

    try:
        cinema._exit_when_unused(app, server, clock=lambda: now[0], sleep=sleep, **kwargs)
    except TimeoutError:
        pass
    return server.stopped


def test_app_exits_after_the_window_says_goodbye(client):
    presence = client.application.extensions["cinema_presence"]
    presence.update(last_seen=1000.0, bye_at=1000.0)
    assert _run_exit_watch(client, [lambda now: None] * 4) is True


def test_reload_does_not_exit(client):
    presence = client.application.extensions["cinema_presence"]
    presence.update(last_seen=1000.0, bye_at=1000.0)
    keep_polling = lambda now: presence.update(last_seen=now)  # noqa: E731 - the reloaded page polls again
    assert _run_exit_watch(client, [keep_polling] * 10) is False


@pytest.mark.parametrize("key", ["s", "m"])
def test_running_bot_keeps_the_app_alive_without_a_window(client, key):
    app = client.application
    presence = app.extensions["cinema_presence"]
    presence.update(last_seen=0.0, bye_at=1.0)  # window long gone
    bot = _bots(app)[key]

    def set_running(value):
        if key == "s":
            bot.app.bot_state["running"] = value
        else:
            bot.manager.jobs["default"].running = value

    set_running(True)
    assert _run_exit_watch(client, [lambda now: None] * 10) is False
    set_running(False)
    assert _run_exit_watch(client, [lambda now: None] * 2) is True


def test_bye_is_recorded_and_polling_counts_as_presence(client):
    presence = client.application.extensions["cinema_presence"]
    assert client.post("/api/bye").status_code == 204
    said_bye, seen_before = presence["bye_at"], presence["last_seen"]
    assert said_bye > 0 and presence["last_seen"] == seen_before  # /api/bye itself is not presence
    client.get("/api/jobs")
    assert presence["last_seen"] >= said_bye


def test_calm_loop_covers_open_showtimes_chromes_and_survives_errors(tmp_path, monkeypatch):
    from cinema_app import calm

    app = _app(tmp_path, monkeypatch, port_open=lambda port: port == 9333)
    assert app.extensions["cinema_calm_ports"]() == [9333]  # only Chromes that are open, only bots that ask for it

    calmed, rounds = [], iter(range(3))

    def fake_calm(port):
        calmed.append(port)
        if port == 9333:
            raise OSError("Chrome is closing")

    def sleep(_seconds):
        if next(rounds, None) is None:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        calm.calm_loop(lambda: [9333, 9334], sleep=sleep, calm=fake_calm)
    assert calmed == [9333, 9334] * 4  # one failing Chrome never blocks the others or stops the loop
    assert "iterations === Infinity" in calm.CALM_JS and "__cinemaCalm" in calm.CALM_JS
