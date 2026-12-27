"""Discord 遙控（cinema_app.discord_remote）與通知中樞（ticket_bot.notifications.hub）。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from cinema_app import discord_remote as remote
from ticket_bot.contract import BotError, job_snapshot
from ticket_bot.notifications import hub
from ticket_bot.notifications.discord import send_discord

OWNER = "123456789012345678"


@pytest.fixture(autouse=True)
def _no_sink():
    hub.detach()
    yield
    hub.detach()


class FakeBot:
    def __init__(self, key="s", label="秀泰", jobs=None, mention=OWNER):
        self.key, self.label, self.mention = key, label, mention
        self._jobs = jobs if jobs is not None else [self.job()]
        self.calls: list = []
        self.broken = False

    @staticmethod
    def job(id="default", status="running", **extra):
        values = {"id": id, "name": "主要任務", "debug_port": 9222, "status": status,
                  "running": status == "running", "browser_open": True, "summary": "鬼滅 · 19:30 · 2 張"}
        values.update(extra)
        return job_snapshot(**values)

    def describe(self):
        return {"label": self.label, "steps": ["場次", "票種", "選位"],
                "texts": {"done": "已到確認訂單頁", "blocked": "被秀泰擋下", "alert_title": "已到確認訂單頁！",
                          "alert_text": "請馬上到 Chrome 送出訂單並付款。", "success_hint": "請到 Chrome 送出訂單"}}

    def jobs(self):
        if self.broken:
            raise RuntimeError("boom")
        return [dict(job) for job in self._jobs]

    def discord(self):
        return {"configured": True, "enabled": True, "mention_user_id": self.mention}

    def stop(self, job_id):
        self.calls.append(("stop", job_id))
        return {"status": "stopping"}

    def focus_browser(self, job_id):
        self.calls.append(("focus", job_id))
        return {"message": "已切到 Chrome"}


class FakeIO:
    def __init__(self):
        self.sent: list = []     # (id, message, reply_to)
        self.edits: list = []    # (id, message)
        self.gone: set = set()
        self.fail_sends = 0

    async def send(self, message, reply_to=None):
        if self.fail_sends:
            self.fail_sends -= 1
            raise RuntimeError("discord down")
        mid = 1000 + len(self.sent)
        self.sent.append((mid, message, reply_to))
        return mid

    async def edit(self, message_id, message):
        if message_id in self.gone:
            return False
        self.edits.append((message_id, message))
        return True


def core_for(tmp_path, *bots, owner=""):
    clock = {"now": 0.0}
    core = remote.RemoteCore(list(bots), remote.CardStore(tmp_path / "cards.json"), owner_id=owner,
                             clock=lambda: clock["now"])
    return core, clock


def run(coro):
    return asyncio.run(coro)


# ---------- 通知中樞 ----------

def test_send_discord_hands_cinema_alerts_to_the_remote_without_touching_the_webhook(monkeypatch):
    received = []
    hub.attach(lambda alert: received.append(alert) or True)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: pytest.fail("webhook must not be used"))

    assert run(send_discord(webhook_url="", event_name="鬼滅", status="搶票成功", platform="showtimes",
                            details="座位 F7", job="s:abc"))
    alert = received[0]
    assert (alert.platform, alert.job_id, alert.kind, alert.title, alert.details) == ("s", "abc", "handoff", "鬼滅", "座位 F7")


def test_send_discord_uses_the_current_job_and_classifies_blocks():
    received = []
    hub.attach(lambda alert: received.append(alert) or True)

    async def flow():
        hub.current_job.set("v:job1")
        return await send_discord(webhook_url="", event_name="E", status="被威秀阻擋，已停止", platform="vieshow")

    assert run(flow())
    assert received[0].uid == "v:job1" and received[0].kind == "blocked"


def test_test_messages_and_other_platforms_still_use_the_webhook(monkeypatch):
    hub.attach(lambda alert: pytest.fail("must not reach the remote"))
    posted = []

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json, timeout):
            posted.append(json)
            return httpx.Response(204)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    assert run(send_discord(webhook_url="https://discord.com/api/webhooks/1/x", event_name="E",
                            status="測試", platform="showtimes", test=True))
    assert run(send_discord(webhook_url="https://discord.com/api/webhooks/1/x", event_name="E", platform="tixcraft"))
    assert len(posted) == 2


def test_falls_back_to_webhook_when_the_remote_refuses(monkeypatch):
    hub.attach(lambda alert: False)
    assert run(send_discord(webhook_url="", event_name="E", platform="showtimes")) is False


def test_publish_survives_a_broken_sink():
    def boom(alert):
        raise RuntimeError("x")

    hub.attach(boom)
    assert hub.publish(hub.Alert(platform="s")) is False


def test_classify():
    assert hub.classify("搶票成功") == "handoff"
    assert hub.classify("搶票警告：要登入") == "attention"
    assert hub.classify("任務異常停止") == "error"
    assert hub.classify("被威秀阻擋，已停止") == "blocked"


def test_vieshow_notifications_can_deliver_through_the_remote(tmp_path):
    from ticket_bot.web.notifications import NotificationService

    service = NotificationService(tmp_path / ".env", "", sender=None, persist=None)
    assert not service.can_deliver
    hub.attach(lambda alert: True)
    assert service.can_deliver


def test_vieshow_jobs_know_their_reference(tmp_path):
    from types import SimpleNamespace

    from ticket_bot.web.jobs import JobRegistry
    from ticket_bot.web.storage import SettingsStore

    default = SimpleNamespace()
    registry = JobRegistry(tmp_path, default, SettingsStore(tmp_path / "s.json"), SimpleNamespace,
                           lambda port: False)
    job = registry.create("第二場")
    assert default.job_ref == "v:default" and job.controller.job_ref == f"v:{job.id}"


def test_miramar_deliver_hands_alerts_to_the_remote(tmp_path, monkeypatch):
    from miramar_bot.notifications import DiscordNotifier

    env = tmp_path / ".env"
    env.write_text("DISCORD_ENABLED=true\n", encoding="utf-8")
    notifier = DiscordNotifier(tmp_path / "m.json", env)
    notifier.job_ref = "m:job7"
    received = []
    hub.attach(lambda alert: received.append(alert) or True)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: pytest.fail("webhook must not be used"))

    result = {"status": "awaiting_payment", "details": {"movie": "沙丘", "seats": ["F7", "F8"]}}
    assert notifier.deliver({"ticket_count": 2}, result) == "sent"
    alert = received[0]
    assert (alert.uid, alert.kind, alert.title) == ("m:job7", "handoff", "沙丘")
    assert "F7、F8" in alert.details


def test_miramar_disabled_notifications_stay_quiet(tmp_path):
    from miramar_bot.notifications import DiscordNotifier

    env = tmp_path / ".env"
    env.write_text("DISCORD_ENABLED=false\n", encoding="utf-8")
    hub.attach(lambda alert: pytest.fail("disabled notifications must not be sent"))
    assert DiscordNotifier(tmp_path / "m.json", env).deliver({}, {"status": "error"}) == "disabled"


# ---------- 設定 ----------

def test_load_config_reads_env_file(tmp_path):
    (tmp_path / ".env").write_text(
        "DISCORD_BOT_TOKEN=tok\nDISCORD_REMOTE_CHANNEL_ID=42\nDISCORD_OWNER_ID=7\n", encoding="utf-8")
    config = remote.load_config(tmp_path, environ={})
    assert config.ready and (config.token, config.channel_id, config.owner_id) == ("tok", 42, "7")


def test_load_config_needs_token_and_channel_and_respects_switch(tmp_path):
    assert not remote.load_config(tmp_path, environ={"DISCORD_BOT_TOKEN": "tok"}).ready
    environ = {"DISCORD_BOT_TOKEN": "tok", "DISCORD_REMOTE_CHANNEL_ID": "42", "DISCORD_REMOTE_ENABLED": "false"}
    assert not remote.load_config(tmp_path, environ=environ).ready


def test_start_returns_none_without_config(tmp_path, monkeypatch):
    for key in ("DISCORD_BOT_TOKEN", "DISCORD_REMOTE_CHANNEL_ID"):
        monkeypatch.delenv(key, raising=False)
    assert remote.start([FakeBot()], tmp_path) is None


def test_parse_custom_id():
    assert remote.parse_custom_id("cr:stop:s:abc") == ("stop", "s:abc")
    assert remote.parse_custom_id(remote.custom_id("focus", "v:default")) == ("focus", "v:default")
    assert remote.parse_custom_id("cr:stop:s") is None
    assert remote.parse_custom_id("other:stop:s:abc") is None


# ---------- 狀態卡 ----------

def test_sync_posts_one_card_per_job_and_only_edits_on_change(tmp_path):
    bot = FakeBot()
    core, _ = core_for(tmp_path, bot)
    io = FakeIO()

    run(core.sync(io))
    assert len(io.sent) == 1 and not io.edits
    card = io.sent[0][1]
    assert card.silent and not card.mention
    assert card.embed["title"] == "秀泰｜主要任務"
    assert [b.label for b in card.buttons] == ["停止", "叫出 Chrome", "靜音警告", "更新"]

    run(core.sync(io))
    assert not io.edits                                   # 沒變就不動

    bot._jobs = [FakeBot.job(status="success")]
    run(core.sync(io))
    assert len(io.edits) == 1 and len(io.sent) == 1        # 同一張卡原地更新
    assert "已到確認訂單頁" in io.edits[0][1].embed["fields"][0]["value"]
    assert json.loads((tmp_path / "cards.json").read_text())["cards"] == {"s:default": 1000}


def test_log_only_changes_are_throttled(tmp_path):
    bot = FakeBot(jobs=[FakeBot.job(last_log="a")])
    core, clock = core_for(tmp_path, bot)
    io = FakeIO()
    run(core.sync(io))
    bot._jobs = [FakeBot.job(last_log="b")]
    run(core.sync(io))
    assert not io.edits
    clock["now"] = remote.LOG_REFRESH_SECONDS
    run(core.sync(io))
    assert len(io.edits) == 1


def test_restart_reuses_saved_card_and_reposts_deleted_ones(tmp_path):
    (tmp_path / "cards.json").write_text(json.dumps({"cards": {"s:default": 555}, "muted": []}))
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()
    run(core.sync(io))
    assert io.edits[0][0] == 555 and not io.sent

    io2 = FakeIO()
    io2.gone.add(555)
    core2, _ = core_for(tmp_path, FakeBot())
    run(core2.sync(io2))
    assert len(io2.sent) == 1 and core2.store.cards["s:default"] == 1000


def test_removed_jobs_are_marked_but_unreadable_bots_are_left_alone(tmp_path):
    bot = FakeBot(jobs=[FakeBot.job(), FakeBot.job(id="two")])
    core, _ = core_for(tmp_path, bot)
    io = FakeIO()
    run(core.sync(io))

    bot.broken = True
    run(core.sync(io))
    assert set(core.store.cards) == {"s:default", "s:two"}

    bot.broken = False
    bot._jobs = [FakeBot.job()]
    run(core.sync(io))
    assert set(core.store.cards) == {"s:default"}
    assert "任務已移除" in io.edits[-1][1].embed["title"]


def test_blocked_card_shows_reason(tmp_path):
    bot = FakeBot(jobs=[FakeBot.job(status="error", blocked_reason="需要登入")])
    core, _ = core_for(tmp_path, bot)
    io = FakeIO()
    run(core.sync(io))
    embed = io.sent[0][1].embed
    assert embed["color"] == remote.BLOCKED_COLOR
    assert "被秀泰擋下" in embed["fields"][0]["value"]
    assert any(field["name"] == "原因" and field["value"] == "需要登入" for field in embed["fields"])


def test_card_redacts_webhooks_in_logs(tmp_path):
    bot = FakeBot(jobs=[FakeBot.job(last_log="post https://discord.com/api/webhooks/1/secret")])
    core, _ = core_for(tmp_path, bot)
    io = FakeIO()
    run(core.sync(io))
    assert "secret" not in json.dumps(io.sent[0][1].embed, ensure_ascii=False)


# ---------- 提醒 ----------

def test_handoff_alert_replies_to_the_card_and_pings_the_owner(tmp_path):
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()
    alert = hub.Alert(platform="s", job_id="default", kind="handoff", title="鬼滅", status="搶票成功", details="座位 F7")
    assert run(core.deliver(io, alert))
    _, message, reply_to = io.sent[-1]
    assert reply_to == core.store.cards["s:default"]
    assert message.mention == OWNER and message.content.startswith(f"<@{OWNER}> 🎟️ 秀泰｜主要任務｜已到確認訂單頁！")
    assert not message.silent
    assert "請馬上到 Chrome" in message.embed["description"] and "座位 F7" in message.embed["description"]
    assert [b.label for b in message.buttons] == ["叫出 Chrome", "停止"]


def test_alert_shows_the_cinema_name_when_known(tmp_path):
    received = []
    hub.attach(lambda alert: received.append(alert) or True)
    assert run(send_discord(webhook_url="", event_name="鬼滅", platform="showtimes", job="s:default",
                            cinema="台中文心秀泰"))
    core, _ = core_for(tmp_path, FakeBot())
    assert core.alert_message(received[0]).embed["fields"][0] == {"name": "影城", "value": "台中文心秀泰", "inline": True}


def test_muted_jobs_only_ping_for_must_see_alerts(tmp_path):
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()
    run(core.sync(io))
    core.store.muted.add("s:default")

    run(core.deliver(io, hub.Alert(platform="s", job_id="default", kind="attention", status="要登入")))
    quiet = io.sent[-1][1]
    assert quiet.silent and not quiet.mention and "<@" not in quiet.content

    run(core.deliver(io, hub.Alert(platform="s", job_id="default", kind="handoff")))
    assert io.sent[-1][1].mention == OWNER


def test_alert_without_owner_does_not_ping(tmp_path):
    core, _ = core_for(tmp_path, FakeBot(mention=""))
    io = FakeIO()
    run(core.deliver(io, hub.Alert(platform="s", job_id="default", kind="handoff")))
    assert not io.sent[-1][1].mention


def test_alert_for_unknown_job_is_posted_on_its_own(tmp_path):
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()
    run(core.deliver(io, hub.Alert(platform="s", kind="error", title="E", status="任務異常停止")))
    _, message, reply_to = io.sent[-1]
    assert reply_to is None and not message.buttons


def _webhook_posts(monkeypatch):
    posts = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            posts.append(kwargs["json"])
            return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    return posts


async def _no_sleep(_):
    return None


def test_alert_falls_back_to_the_webhook_when_the_remote_cannot_send(tmp_path, monkeypatch):
    posts, received = _webhook_posts(monkeypatch), []
    hub.attach(lambda alert: received.append(alert) or True)
    assert run(send_discord(webhook_url="https://discord.com/api/webhooks/1/x", event_name="鬼滅",
                            platform="showtimes", job="s:default", cinema="台中文心秀泰"))
    assert posts == []
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()

    async def scenario():
        await core.sync(io)
        io.fail_sends = 99
        return await core.deliver(io, received[0], sleep=_no_sleep)

    assert run(scenario()) is True
    assert [post["embeds"][0]["title"] for post in posts] == ["鬼滅"]
    assert len(received) == 1                    # 改走 Webhook 時不能又繞回遙控


def test_miramar_alert_falls_back_to_the_webhook(tmp_path):
    from miramar_bot.notifications import DiscordNotifier

    received, calls = [], []
    notifier = DiscordNotifier(tmp_path / "discord.json", tmp_path / ".env")
    notifier._settings = lambda: {"enabled": True, "webhook": "https://discord.com/api/webhooks/1/x", "mention": ""}
    hub.attach(lambda alert: received.append(alert) or True)
    result = {"status": "error"}
    assert notifier.deliver({}, result) == "sent"
    notifier.deliver = lambda config, value, **kwargs: calls.append((value, kwargs)) or "sent"
    assert received[0].fallback() is True
    assert calls == [(result, {"via_remote": False})]


def test_alert_is_sent_before_other_cards_are_updated(tmp_path):
    bot = FakeBot(jobs=[FakeBot.job(id="a"), FakeBot.job(id="b")])
    core, _ = core_for(tmp_path, bot)
    order = []

    class IO(FakeIO):
        async def send(self, message, reply_to=None):
            order.append("send")
            return await super().send(message, reply_to)

        async def edit(self, message_id, message):
            order.append("edit")
            return await super().edit(message_id, message)

    async def scenario():
        io = IO()
        await core.sync(io)
        order.clear()
        for job in bot._jobs:
            job["phase_label"] = "選位"
        await core.deliver(io, hub.Alert("s", "a", "handoff", status="搶票成功"))

    run(scenario())
    assert order[0] == "send" and order.count("edit") == 2


def test_alert_retries_then_gives_up(tmp_path):
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()
    run(core.sync(io))
    io.fail_sends = 1
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    assert run(core.deliver(io, hub.Alert(platform="s", job_id="default"), sleep=sleep))
    io.fail_sends = 99
    assert not run(core.deliver(io, hub.Alert(platform="s", job_id="default"), sleep=sleep))
    assert delays[:1] == [remote.ALERT_RETRIES[0]]


# ---------- 按鈕 ----------

def test_only_the_owner_can_press_buttons(tmp_path):
    bot = FakeBot()
    core, _ = core_for(tmp_path, bot)
    reply = run(core.handle(FakeIO(), "999", "cr:stopok:s:default"))
    assert "擁有者" in reply.text and not bot.calls


def test_no_owner_means_no_controls(tmp_path):
    bot = FakeBot(mention="")
    core, _ = core_for(tmp_path, bot)
    assert "DISCORD_OWNER_ID" in run(core.handle(FakeIO(), OWNER, "cr:stopok:s:default")).text
    assert not bot.calls


def test_stop_asks_for_confirmation_first(tmp_path):
    bot = FakeBot()
    core, _ = core_for(tmp_path, bot)
    io = FakeIO()
    reply = run(core.handle(io, OWNER, "cr:stop:s:default"))
    assert not bot.calls and reply.buttons[0].custom_id == "cr:stopok:s:default"

    reply = run(core.handle(io, OWNER, "cr:stopok:s:default"))
    assert bot.calls == [("stop", "default")] and "停止" in reply.text


def test_focus_and_bot_errors(tmp_path):
    bot = FakeBot()
    core, _ = core_for(tmp_path, bot, owner=OWNER)
    assert run(core.handle(FakeIO(), OWNER, "cr:focus:s:default")).text == "已切到 Chrome"

    def refuse(job_id):
        raise BotError("Chrome 沒開", 409)

    bot.focus_browser = refuse
    assert run(core.handle(FakeIO(), OWNER, "cr:focus:s:default")).text == "Chrome 沒開"


def test_mute_is_saved_and_redraws_the_card(tmp_path):
    core, _ = core_for(tmp_path, FakeBot())
    io = FakeIO()
    run(core.sync(io))
    run(core.handle(io, OWNER, "cr:mute:s:default"))
    assert json.loads((tmp_path / "cards.json").read_text())["muted"] == ["s:default"]
    assert "取消靜音" in [b.label for b in io.edits[-1][1].buttons]
    run(core.handle(io, OWNER, "cr:unmute:s:default"))
    assert not core.store.muted


def test_unknown_buttons_and_platforms(tmp_path):
    core, _ = core_for(tmp_path, FakeBot(), owner=OWNER)
    assert "看不懂" in run(core.handle(FakeIO(), OWNER, "cr:delete:s:default")).text
    assert "沒有這家" in run(core.handle(FakeIO(), OWNER, "cr:stop:x:default")).text
    assert "看不懂" in run(core.handle(FakeIO(), OWNER, "garbage")).text


def test_discord_state_reports_remote(tmp_path):
    from cinema_app.app import create_app

    app = create_app(bots=[])
    client = app.test_client()
    assert client.get("/api/discord").get_json()["remote"] == {"configured": False, "online": False, "error": ""}


# ---------- discord.py 那一層（不連網，用假頻道） ----------

def test_discord_layer_builds_real_discord_objects(tmp_path):
    discord = pytest.importorskip("discord")

    class Sent:
        def __init__(self, id):
            self.id = id

    class Partial:
        def __init__(self, channel, mid):
            self.channel, self.mid = channel, mid

        async def edit(self, **kwargs):
            if self.mid == 404:
                raise discord.NotFound(type("R", (), {"status": 404, "reason": "x"})(), "gone")
            self.channel.edits.append((self.mid, kwargs))

    class Channel:
        id = 42

        def __init__(self):
            self.sends, self.edits = [], []

        async def send(self, **kwargs):
            self.sends.append(kwargs)
            return Sent(77)

        def get_partial_message(self, mid):
            return Partial(self, mid)

    bot = FakeBot()
    dr = remote.DiscordRemote([bot], remote.RemoteConfig("tok", 42), tmp_path / "cards.json")
    dr.channel = Channel()
    assert dr._sink(hub.Alert(platform="s")) is False          # 沒上線：呼叫方改走 Webhook

    async def flow():
        core, io = dr.core, dr
        await core.sync(io)
        await core.deliver(io, hub.Alert(platform="s", job_id="default", kind="handoff", title="鬼滅"))
        await core.sync(io, force={"s:default"})
        return await io.edit(404, core.card("s:default", None))

    assert asyncio.run(flow()) is False
    card, alert = dr.channel.sends
    assert isinstance(card["embed"], discord.Embed) and card["silent"] is True and card["content"] is None
    assert [item.label for item in card["view"].children] == ["停止", "叫出 Chrome", "靜音警告", "更新"]
    assert card["allowed_mentions"].users is False
    assert alert["reference"].message_id == 77 and alert["silent"] is False
    assert [user.id for user in alert["allowed_mentions"].users] == [int(OWNER)]
    assert alert["allowed_mentions"].everyone is False and alert["allowed_mentions"].roles is False
    assert dr.channel.edits and dr.channel.edits[0][0] == 77
