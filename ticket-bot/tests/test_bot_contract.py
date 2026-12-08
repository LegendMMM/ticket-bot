"""每隻 BOT 都要通過同一組合約檢查（合約見 ticket_bot.contract）。

接新的影城：在 BUILDERS 加一行，這個檔的測試就會自動檢查它。
不連線真實網站、不開 Chrome、不碰真實設定。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from miramar_bot import contract as miramar  # noqa: E402
from showtimes_bot.contract import ShowtimesBot  # noqa: E402
from ticket_bot.contract import BotError, check_describe, check_job, check_status, discord_preferences  # noqa: E402
from ticket_bot.web import app as vieshow_app  # noqa: E402
from ticket_bot.web.contract import VieShowBot  # noqa: E402


def _closed(_port):
    return False


BUILDERS = {
    "v": lambda tmp: VieShowBot(tmp / "config.yaml"),
    "s": lambda tmp: ShowtimesBot(tmp / "showtimes" / "config.yaml", port_open=_closed),
    "m": lambda tmp: miramar.MiramarBot(tmp / "miramar" / "config.json", port_open=_closed,
                                         env_path=tmp / "showtimes" / ".env"),
}


@pytest.fixture(params=list(BUILDERS))
def bot(request, tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(vieshow_app, "_is_local_port_open", _closed)
    (tmp_path / "showtimes").mkdir()
    built = BUILDERS[request.param](tmp_path)
    assert built.key == request.param
    return built


@pytest.fixture
def miramar_bot(tmp_path):
    return BUILDERS["m"](tmp_path)


def test_describe_jobs_and_status_follow_the_contract(bot):
    meta = bot.describe()
    check_describe(meta)
    assert meta["key"] == bot.key and meta["label"] == bot.label and meta["legacy_port"] == bot.legacy_port
    jobs = bot.jobs()
    assert [job["id"] for job in jobs] == ["default"]
    for job in jobs:
        check_job(job)
        assert job["status"] == "idle" and not job["running"] and not job["browser_open"]
    snapshot = bot.status("default")
    check_status(snapshot)
    assert snapshot["status"] == "idle" and snapshot["step"] == -1
    assert bot.running() is False


def test_refusals_are_bot_errors_with_an_http_status(bot):
    for refused in (lambda: bot.status("nope"), lambda: bot.stop("nope"), lambda: bot.focus_browser("nope")):
        with pytest.raises(BotError) as error:
            refused()
        assert error.value.status == 404
    with pytest.raises(BotError) as error:
        bot.stop("default")                      # nothing is running
    assert error.value.status == 400
    with pytest.raises(BotError) as error:
        bot.focus_browser("default")             # its Chrome is closed
    assert error.value.status == 409 and error.value.extra["debug_port"] == bot.jobs()[0]["debug_port"]


def test_jobs_can_be_added_and_only_removed_or_renamed_where_the_bot_says_so(bot):
    capabilities = bot.describe()["capabilities"]
    created = bot.create_job("二號")
    assert set(created) >= {"id", "name", "debug_port"} and created["name"] == "二號"
    listed = {job["id"]: job for job in bot.jobs()}
    assert set(listed) == {"default", created["id"]}
    assert listed[created["id"]]["debug_port"] == created["debug_port"] != listed["default"]["debug_port"]
    assert listed[created["id"]]["removable"] is ("delete" in capabilities)
    assert listed[created["id"]]["renamable"] is ("rename" in capabilities)
    assert not listed["default"]["removable"]
    if listed["default"]["renamable"]:           # 有些 BOT 連預設任務都能改名；說能改就真的要能改
        bot.rename_job("default", "主力")
        assert {job["id"]: job["name"] for job in bot.jobs()}["default"] == "主力"
    else:
        with pytest.raises(BotError):
            bot.rename_job("default", "主力")

    if "rename" in capabilities:
        bot.rename_job(created["id"], "改名")
        assert {job["name"] for job in bot.jobs()} >= {"改名"}
    else:
        with pytest.raises(BotError):
            bot.rename_job(created["id"], "改名")
    if "delete" in capabilities:
        bot.delete_job(created["id"])
        assert [job["id"] for job in bot.jobs()] == ["default"]
    else:
        with pytest.raises(BotError):
            bot.delete_job(created["id"])
        assert len(bot.jobs()) == 2


def test_shared_discord_preferences_reach_every_bot(bot):
    state = bot.discord()
    assert state["configured"] is False and isinstance(state["enabled"], bool) and isinstance(state["mention_user_id"], str)
    bot.apply_discord(discord_preferences({"enabled": False, "mention_user_id": ""}))
    assert bot.discord()["enabled"] is False
    bot.apply_discord(discord_preferences({"enabled": True, "mention_user_id": "123456789012345678"}))
    assert bot.discord()["enabled"] is True


def test_discord_preferences_are_validated_once_for_everyone():
    assert discord_preferences({"enabled": True, "mention_user_id": " 123456789012345678 "}) == {
        "enabled": True, "mention_user_id": "123456789012345678"}
    for bad in ({"enabled": "yes"}, {"enabled": True, "mention_user_id": "abc"}, {"enabled": True, "mention_user_id": "123"}):
        with pytest.raises(ValueError):
            discord_preferences(bad)


# ---------- 美麗華：狀態翻譯與通用面板 ----------

@pytest.mark.parametrize(("native", "running", "expected"), [
    ("idle", False, "idle"), ("starting", True, "starting"), ("waiting_sale", True, "running"),
    ("selecting_seats", True, "running"), ("stopping", True, "stopping"), ("stopped", False, "stopped"),
    ("awaiting_payment", False, "success"), ("awaiting_payment", True, "success"),
    ("login_required", False, "error"), ("needs_attention", False, "error"), ("timed_out", False, "error"),
    ("error", False, "error"),
])
def test_miramar_statuses_translate_to_the_shared_vocabulary(native, running, expected):
    assert miramar._status(native, running) == expected


def test_miramar_snapshot_reports_progress_and_what_needs_the_user(miramar_bot):
    job = miramar_bot.manager.jobs["default"]
    job.running = True
    job.on_status({"status": "selecting_seats", "message": "正在選位。"})
    listed, snapshot = miramar_bot.jobs()[0], miramar_bot.status("default")
    check_job(listed)
    check_status(snapshot)
    assert (listed["status"], listed["step"], listed["phase_label"]) == ("running", 3, "選位中")
    assert snapshot["logs"][-1].endswith("正在選位。") and listed["last_log"] == "正在選位。"
    assert miramar_bot.running() is True

    job.running = False
    job.on_status({"status": "login_required", "message": "請先登入。"})
    listed = miramar_bot.jobs()[0]
    assert listed["status"] == "error" and listed["blocked_reason"] == "請先登入。" and listed["step"] == -1

    job.on_status({"status": "awaiting_payment", "message": "付款畫面已核對。", "details": {"summary": ["座位 G12", "NT$300"]}})
    snapshot = miramar_bot.status("default")
    assert snapshot["status"] == "success" and snapshot["step"] == 5 and snapshot["detail"] == "座位 G12\nNT$300"

    assert miramar_bot.reset("default", {})["navigated"] is False
    snapshot = miramar_bot.status("default")
    assert snapshot["status"] == "idle" and snapshot["logs"] == [] and snapshot["detail"]


def test_miramar_form_values_become_its_own_config():
    url = "https://www.miramarcinemas.tw/Booking/TicketType?id=11111111-1111-1111-1111-111111111111&session=42"
    data = miramar.start_payload({"target_mode": "url", "target_url": f"  {url} ", "movie_name": "不該留下", "ticket_count": "2",
                                  "wait_seconds": "5", "sale_time": "2030-01-02T12:00", "seat_mode": "first",
                                  "anchor": "G12", "allow_split": True})
    assert data["target_url"] == url and data["movie_name"] == "" and data["ticket_count"] == 2
    assert data["wait_seconds"] == 5 and data["sale_time"] == "2030-01-02T12:00:00+08:00"
    assert data["anchor"] == "" and data["allow_split"] is True and data["ticket_type"] == "活動票"
    discover = miramar.start_payload({"target_mode": "discover", "target_url": url, "movie_name": "片名", "wait_seconds": "2.5"})
    assert discover["target_url"] == "" and discover["movie_name"] == "片名" and discover["wait_seconds"] == 2.5
    with pytest.raises(BotError):
        miramar.start_payload({"ticket_count": "兩張"})


def test_miramar_start_rejects_bad_settings_before_touching_chrome(miramar_bot):
    with pytest.raises(BotError) as error:
        miramar_bot.start("default", {"settings": {"target_mode": "url", "target_url": "https://example.com/x"}})
    assert error.value.status == 400 and miramar_bot.running() is False


def test_miramar_settings_never_bring_back_a_past_sale_time(miramar_bot):
    job = miramar_bot.manager.jobs["default"]
    job.config = {**job.config, "sale_time": "2020-01-01T12:00:00+08:00", "ticket_count": 3}
    settings = miramar_bot.settings("default")
    assert settings["sale_time"] == "" and settings["ticket_count"] == "3"
    future = datetime.now(miramar.TAIPEI) + timedelta(days=2)
    job.config = {**job.config, "sale_time": future.isoformat(timespec="seconds")}
    assert miramar_bot.settings("default")["sale_time"] == future.strftime("%Y-%m-%dT%H:%M")
    assert miramar_bot.jobs()[0]["sale_at"] == future.strftime("%Y-%m-%d %H:%M")


def test_miramar_inspect_offers_the_page_as_form_values(miramar_bot):
    good = "https://www.miramarcinemas.tw/Booking/TicketType?id=11111111-1111-1111-1111-111111111111&session=42"
    job = miramar_bot.manager.jobs["default"]
    job.inspect = lambda: {
        "state": "timetable", "movie": "片名", "date": "", "time": "", "url": "https://www.miramarcinemas.tw/Timetable/Index",
        "tickets": [{"name": "活動票"}, {"name": ""}],
        "showtimes": [{"url": good, "movie": "片名", "date": "12/05", "time": "19:30"},
                      {"url": "https://evil.example/Booking/TicketType?id=x&session=1", "movie": "假的"}],
    }
    result = miramar_bot.inspect("default")
    assert result["values"] == {} and "場次列表" in result["summary"]          # a list page is not a target
    assert result["choices"] == [{"label": "片名 · 12/05 · 19:30", "values": {"target_url": good, "ticket_type": "活動票"}}]
    assert result["options"] == {"ticket_type": ["活動票"]} and result["choices_hint"]

    job.inspect = lambda: {"state": "tickets", "url": good, "identity": {"movie_id": "x", "session": "42"}, "tickets": []}
    assert miramar_bot.inspect("default")["values"] == {"target_url": good}


def test_miramar_extra_action_releases_only_that_jobs_seat_claims(miramar_bot):
    assert [action["key"] for action in miramar_bot.describe()["actions"]] == ["release"]
    assert miramar_bot.action("default", "release")["message"]
    with pytest.raises(BotError) as error:
        miramar_bot.action("default", "format-disk")
    assert error.value.status == 404
    miramar_bot.manager.jobs["default"].running = True
    with pytest.raises(BotError) as error:           # never while it is working
        miramar_bot.action("default", "release")
    assert error.value.status == 409
