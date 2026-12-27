"""Discord 遙控：把派遣板搬到 Discord 頻道裡。

- 每個任務一張狀態卡，同一則訊息原地更新（不洗版、不 ping）。
- BOT 送出的提醒（接手、被擋、需要處理）接在該任務的狀態卡底下，需要時才 ping。
- 卡片與提醒上有按鈕：停止（會先確認）、把 Chrome 叫到前面、靜音警告、更新。

只透過共同合約（ticket_bot.contract）操作 BOT，跟派遣板網頁走的是同一條路。
Discord 上只能「看、停止、叫出 Chrome」，不會開始任務、送出訂單或付款。
只有擁有者（DISCORD_OWNER_ID，沒設就用通知設定的「通知對象 ID」）能按按鈕。

這個檔分兩層：
- RemoteCore：卡片、提醒、按鈕的全部邏輯，不依賴 discord.py（測試直接用它）。
- DiscordRemote：用 discord.py 連上 Discord，在自己的執行緒跑，把 Core 的訊息送出去。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from ticket_bot.contract import BotError
from ticket_bot.notifications import hub
from ticket_bot.web.notifications import redact

logger = logging.getLogger("cinema_app.discord_remote")

POLL_SECONDS = 3.0
LOG_REFRESH_SECONDS = 20.0     # 只有「最近紀錄」變了的話，卡片最多這麼久更新一次
ALERT_RETRIES = (2.0, 5.0)     # 提醒送失敗時，隔幾秒再試
ALERT_TIMEOUT = 15.0           # 一次送出最多等這麼久；網路卡住時才能改走 Webhook
PREFIX = "cr"                  # 按鈕 custom_id 的前綴：cr:<動作>:<平台>:<任務>

STATUS_TEXT = {"idle": "待命", "starting": "啟動中", "running": "執行中", "stopping": "停止中",
               "success": "完成", "error": "已結束", "stopped": "已停止"}
STATUS_ICON = {"idle": "⚪", "starting": "🔵", "running": "🔵", "stopping": "🟡", "success": "🟢",
               "error": "🔴", "stopped": "⚪"}
STATUS_COLOR = {"idle": 0x95A5A6, "starting": 0x3498DB, "running": 0x3498DB, "stopping": 0xF1C40F,
                "success": 0x2ECC71, "error": 0xE74C3C, "stopped": 0x95A5A6}
BLOCKED_COLOR = 0xE67E22
KIND_ICON = {"handoff": "🎟️", "blocked": "⛔", "error": "❌", "attention": "⚠️"}
KIND_COLOR = {"handoff": 0x2ECC71, "blocked": BLOCKED_COLOR, "error": 0xE74C3C, "attention": 0xF1C40F}
# 靜音的任務只有這幾種提醒還會 ping（接手、被擋、結束都是非看不可的）。
ALWAYS_PING = {"handoff", "blocked", "error"}


# ---------- 訊息（與 discord.py 無關的描述） ----------

@dataclass(frozen=True)
class Button:
    custom_id: str
    label: str
    style: str = "secondary"     # primary / secondary / success / danger


@dataclass(frozen=True)
class Message:
    embed: dict
    content: str = ""
    buttons: tuple[Button, ...] = ()
    mention: str = ""            # 要 ping 的使用者 id；空字串不 ping
    silent: bool = False


@dataclass(frozen=True)
class Reply:
    """按鈕的回覆，只有按的人看得到。"""
    text: str
    buttons: tuple[Button, ...] = ()


class RemoteIO(Protocol):
    async def send(self, message: Message, reply_to: int | None = None) -> int: ...
    async def edit(self, message_id: int, message: Message) -> bool: ...   # 訊息被刪掉回 False


def _clip(text: object, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def custom_id(action: str, uid: str) -> str:
    return f"{PREFIX}:{action}:{uid}"


def parse_custom_id(value: str) -> tuple[str, str] | None:
    parts = str(value or "").split(":", 3)
    if len(parts) != 4 or parts[0] != PREFIX or not parts[2] or not parts[3]:
        return None
    return parts[1], f"{parts[2]}:{parts[3]}"


# ---------- 設定 ----------

@dataclass(frozen=True)
class RemoteConfig:
    token: str
    channel_id: int
    owner_id: str = ""           # 空字串：沿用通知設定的「通知對象 ID」

    @property
    def ready(self) -> bool:
        return bool(self.token and self.channel_id)


def _read_env(path: Path) -> dict:
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            if separator and not key.strip().startswith("#"):
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_config(root: Path, environ=os.environ) -> RemoteConfig:
    """專案根目錄 .env 的值優先，其次是環境變數。"""
    values = {**{key: environ[key] for key in ("DISCORD_BOT_TOKEN", "DISCORD_REMOTE_CHANNEL_ID",
                                               "DISCORD_OWNER_ID", "DISCORD_REMOTE_ENABLED") if key in environ},
              **_read_env(root / ".env")}
    if values.get("DISCORD_REMOTE_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return RemoteConfig("", 0)
    channel = values.get("DISCORD_REMOTE_CHANNEL_ID", "").strip()
    owner = values.get("DISCORD_OWNER_ID", "").strip()
    return RemoteConfig(token=values.get("DISCORD_BOT_TOKEN", "").strip(),
                        channel_id=int(channel) if channel.isdigit() else 0,
                        owner_id=owner if owner.isdigit() else "")


# ---------- 卡片與按鈕的存檔（重開後編輯同一張卡，而不是再發一張） ----------

class CardStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.cards: dict[str, int] = {}
        self.muted: set[str] = set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
            self.cards = {str(uid): int(mid) for uid, mid in dict(data.get("cards", {})).items()}
            self.muted = {str(uid) for uid in data.get("muted", [])}
        except (OSError, ValueError, TypeError, AttributeError):
            logger.warning("Discord 遙控的卡片紀錄讀不到，會重新發卡片")

    def save(self) -> None:
        data = {"cards": self.cards, "muted": sorted(self.muted)}
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError:
            logger.warning("Discord 遙控的卡片紀錄寫不進去")


# ---------- 核心邏輯 ----------

@dataclass
class _Seen:
    fingerprint: tuple
    last_log: str
    edited_at: float
    changed_at: datetime


@dataclass
class RemoteCore:
    bots: list
    store: CardStore
    owner_id: str = ""
    clock: object = time.monotonic
    jobs: dict = field(default_factory=dict)        # uid → 最新的任務摘要
    _seen: dict = field(default_factory=dict)       # uid → _Seen
    _lock: asyncio.Lock | None = None

    def __post_init__(self):
        self.by_key = {bot.key: bot for bot in self.bots}
        self._meta: dict[str, dict] = {}

    # --- 小工具 ---

    def owner(self) -> str:
        """可以操作的人；也是提醒要 ping 的人。"""
        if self.owner_id:
            return self.owner_id
        for bot in self.bots:
            try:
                mention = str(bot.discord().get("mention_user_id") or "")
            except Exception:  # noqa: BLE001, S112 - 一家讀不到設定，換下一家
                continue
            if mention.isdigit():
                return mention
        return ""

    def meta(self, key: str) -> dict:
        if key not in self._meta:
            try:
                self._meta[key] = self.by_key[key].describe()
            except Exception:  # noqa: BLE001 - 讀不到就用最少的名稱，不影響其他卡片
                self._meta[key] = {"label": getattr(self.by_key.get(key), "label", key), "steps": [], "texts": {}}
        return self._meta[key]

    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # --- 狀態卡 ---

    def card(self, uid: str, job: dict | None) -> Message:
        key = uid.split(":", 1)[0]
        meta = self.meta(key)
        label = meta.get("label") or key
        if job is None:
            return Message(embed={"title": _clip(f"{label}｜任務已移除", 256), "color": STATUS_COLOR["stopped"],
                                  "description": "這個任務已經從派遣板移除。", "footer": {"text": uid}}, silent=True)
        status = job["status"]
        blocked = job.get("blocked_reason") or ""
        texts = meta.get("texts") or {}
        if status == "success":
            state = f"{STATUS_ICON[status]} {texts.get('done') or STATUS_TEXT[status]}"
        elif status == "error" and blocked:
            state = f"⛔ {texts.get('blocked') or '需要你處理'}"
        else:
            state = f"{STATUS_ICON.get(status, '⚪')} {STATUS_TEXT.get(status, status)}"
        fields = [{"name": "狀態", "value": state, "inline": True},
                  {"name": "Chrome", "value": "已開啟" if job.get("browser_open") else "未開啟", "inline": True}]
        progress = self._progress(meta.get("steps") or [], job)
        if progress:
            fields.append({"name": "進度", "value": progress, "inline": False})
        if job.get("sale_at"):
            fields.append({"name": "開賣", "value": _clip(job["sale_at"], 40), "inline": True})
        if blocked:
            fields.append({"name": "原因", "value": _clip(redact(blocked), 1000), "inline": False})
        if job.get("last_log"):
            fields.append({"name": "最近紀錄", "value": _clip(redact(job["last_log"]), 1000), "inline": False})
        description = _clip(job.get("summary") or "還沒設定要搶的場次", 1000)
        if status == "success" and texts.get("success_hint"):
            description += f"\n**{_clip(texts['success_hint'], 300)}**"
        footer = uid + ("　🔕 警告已靜音" if uid in self.store.muted else "")
        seen = self._seen.get(uid)
        embed = {"title": _clip(f"{label}｜{job.get('name') or job['id']}", 256), "description": description,
                 "color": BLOCKED_COLOR if status == "error" and blocked else STATUS_COLOR.get(status, 0x95A5A6),
                 "fields": fields, "footer": {"text": footer},
                 "timestamp": (seen.changed_at if seen else datetime.now(UTC)).isoformat()}
        return Message(embed=embed, buttons=self._card_buttons(uid, job), silent=True)

    @staticmethod
    def _progress(steps: list, job: dict) -> str:
        if job.get("phase_label") and (job.get("running") or job["status"] in {"starting", "stopping"}):
            current = _clip(job["phase_label"], 100)
        else:
            current = ""
        step = job.get("step", -1)
        if steps and 0 <= step < len(steps):
            trail = " › ".join(f"**{name}**" if index == step else name for index, name in enumerate(steps))
            return f"{trail}\n{current}".strip()
        return current

    def _card_buttons(self, uid: str, job: dict) -> tuple[Button, ...]:
        buttons = []
        if job.get("running") and job["status"] != "stopping":
            buttons.append(Button(custom_id("stop", uid), "停止", "danger"))
        if job.get("browser_open"):
            buttons.append(Button(custom_id("focus", uid), "叫出 Chrome", "primary"))
        muted = uid in self.store.muted
        buttons.append(Button(custom_id("unmute" if muted else "mute", uid), "取消靜音" if muted else "靜音警告"))
        buttons.append(Button(custom_id("refresh", uid), "更新"))
        return tuple(buttons)

    @staticmethod
    def _fingerprint(job: dict) -> tuple:
        return tuple(job.get(key) for key in ("name", "status", "running", "browser_open", "phase_label", "step",
                                              "blocked_reason", "summary", "sale_at"))

    def _collect(self) -> tuple[dict, set]:
        """所有 BOT 的任務；也回傳這次讀取成功的平台（讀不到的平台，卡片不能當成被移除）。"""
        jobs, healthy = {}, set()
        for bot in self.bots:
            try:
                items = bot.jobs()
            except Exception:
                logger.exception("%s 的任務清單讀取失敗（Discord 遙控）", getattr(bot, "label", bot.key))
                continue
            healthy.add(bot.key)
            for job in items:
                jobs[f"{bot.key}:{job['id']}"] = job
        return jobs, healthy

    async def sync(self, io: RemoteIO, *, force: set | frozenset = frozenset()) -> None:
        """讀一次所有任務，有變的卡片就更新。force 裡的卡片不管有沒有變都重畫。"""
        jobs, healthy = await asyncio.to_thread(self._collect)
        async with self.lock():
            self.jobs = jobs
            now = self.clock()
            for uid, job in jobs.items():
                fingerprint, seen = self._fingerprint(job), self._seen.get(uid)
                if seen is None:
                    changed = True              # 第一次看到（包含重開程式後的舊卡片）
                else:
                    changed = (uid in force or seen.fingerprint != fingerprint
                               or (job.get("last_log") != seen.last_log and now - seen.edited_at >= LOG_REFRESH_SECONDS))
                if not changed:
                    continue
                changed_at = (seen.changed_at if seen and seen.fingerprint == fingerprint
                              else datetime.now(UTC))
                self._seen[uid] = _Seen(fingerprint, job.get("last_log", ""), now, changed_at)
                if not await self._put_card(io, uid, job):
                    self._seen.pop(uid, None)   # 沒送成功，下一輪再試
            for uid in [uid for uid in self.store.cards if uid not in jobs and uid.split(":", 1)[0] in healthy]:
                try:
                    await io.edit(self.store.cards[uid], self.card(uid, None))
                except Exception:  # noqa: BLE001 - 舊卡片改不了也沒關係，照樣忘掉它
                    logger.warning("Discord 遙控：已移除任務的卡片更新失敗")
                self.store.cards.pop(uid, None)
                self._seen.pop(uid, None)
                self.store.muted.discard(uid)
                self.store.save()

    async def _put_card(self, io: RemoteIO, uid: str, job: dict) -> bool:
        message = self.card(uid, job)
        try:
            mid = self.store.cards.get(uid)
            if mid and await io.edit(mid, message):
                return True
            self.store.cards[uid] = await io.send(message)
            self.store.save()
            return True
        except Exception:  # 網路或 Discord 的錯，下一輪再試
            logger.warning("Discord 遙控：%s 的狀態卡送不出去，稍後再試", uid, exc_info=True)
            return False

    # --- 提醒 ---

    def alert_message(self, alert: hub.Alert) -> Message:
        key = alert.platform
        meta = self.meta(key) if key in self.by_key else {"label": key, "texts": {}}
        label, texts = meta.get("label") or key, meta.get("texts") or {}
        uid = alert.uid
        job = self.jobs.get(uid) if uid else None
        icon = KIND_ICON.get(alert.kind, "⚠️")
        if alert.kind == "handoff":
            headline = texts.get("alert_title") or "已到接手頁！"
            lead = texts.get("alert_text") or "請馬上到 Chrome 接手。"
        else:
            headline, lead = alert.status or "需要你看一下", ""
        body = [part for part in (lead, f"狀態：**{_clip(redact(alert.status), 300)}**" if alert.status else "",
                                  _clip(redact(alert.details), 3000)) if part]
        if alert.url.startswith("https://"):
            body.append(f"[開啟網頁]({alert.url})")
        fields = [{"name": "影城", "value": alert.cinema or label, "inline": True}]
        if job:
            fields.append({"name": "任務", "value": _clip(job.get("name") or job["id"], 100), "inline": True})
        embed = {"title": _clip(alert.title or headline, 256), "description": _clip("\n\n".join(body), 4000),
                 "color": KIND_COLOR.get(alert.kind, 0xF1C40F), "fields": fields,
                 "timestamp": datetime.now(UTC).isoformat()}
        if uid:
            embed["footer"] = {"text": uid}
        owner = self.owner()
        ping = bool(owner) and (alert.kind in ALWAYS_PING or uid not in self.store.muted)
        name = f"｜{job.get('name')}" if job and job.get("name") else ""
        content = _clip(f"{icon} {label}{name}｜{_clip(headline, 120)}", 1800)
        buttons = []
        if uid and job is not None:
            if job.get("browser_open") or alert.kind == "handoff":
                buttons.append(Button(custom_id("focus", uid), "叫出 Chrome", "primary"))
            if job.get("running"):
                buttons.append(Button(custom_id("stop", uid), "停止", "danger"))
        return Message(embed=embed, content=(f"<@{owner}> " + content) if ping else content,
                       buttons=tuple(buttons), mention=owner if ping else "", silent=not ping)

    async def deliver(self, io: RemoteIO, alert: hub.Alert, *, sleep=asyncio.sleep) -> bool:
        uid = alert.uid
        if uid not in self.jobs:
            try:                                 # 新任務：先把它的狀態卡發出來，提醒才接得上
                await asyncio.wait_for(self.sync(io), ALERT_TIMEOUT)
            except Exception:  # noqa: BLE001 - 卡片發不出來也要送提醒
                logger.warning("Discord 遙控：發提醒前更新狀態卡失敗", exc_info=True)
            delivered = await self._send_alert(io, alert, sleep)
        else:                                    # 提醒先送，不等其他卡片更新
            delivered = await self._send_alert(io, alert, sleep)
            await self.sync(io, force={uid})
        return delivered

    async def _send_alert(self, io: RemoteIO, alert: hub.Alert, sleep) -> bool:
        uid = alert.uid
        message = self.alert_message(alert)
        for attempt, delay in enumerate((0.0, *ALERT_RETRIES)):
            if delay:
                await sleep(delay)
            try:
                await asyncio.wait_for(io.send(message, reply_to=self.store.cards.get(uid) if uid else None),
                                       ALERT_TIMEOUT)
                return True
            except Exception:
                logger.warning("Discord 遙控：提醒送出失敗（第 %d 次）", attempt + 1, exc_info=True)
        if alert.fallback is not None:
            try:
                if await asyncio.to_thread(alert.fallback):
                    logger.warning("Discord 遙控：提醒改走 Webhook 送出")
                    return True
            except Exception:
                logger.warning("Discord 遙控：改走 Webhook 也失敗", exc_info=True)
        logger.error("Discord 遙控：提醒送不出去：%s %s", alert.platform, _clip(alert.status, 80))
        return False

    # --- 按鈕 ---

    async def handle(self, io: RemoteIO, user_id: str, value: str) -> Reply:
        owner = self.owner()
        if not owner or str(user_id) != owner:
            return Reply("只有派遣板的擁有者可以操作。" if owner else "還沒設定擁有者（DISCORD_OWNER_ID），所以按鈕都不能用。")
        parsed = parse_custom_id(value)
        if parsed is None:
            return Reply("看不懂這個按鈕。")
        action, uid = parsed
        key, job_id = uid.split(":", 1)
        bot = self.by_key.get(key)
        if bot is None:
            return Reply("派遣板上沒有這家影城。")
        label = self.meta(key).get("label") or key
        if action == "stop":
            return Reply(f"確定要停止{label}的這個任務？", (Button(custom_id("stopok", uid), "確定停止", "danger"),))
        if action in {"mute", "unmute"}:
            (self.store.muted.add if action == "mute" else self.store.muted.discard)(uid)
            self.store.save()
            await self.sync(io, force={uid})
            return Reply("已靜音：只有接手、被擋、結束才會 ping 你。" if action == "mute" else "已取消靜音。")
        if action == "refresh":
            await self.sync(io, force={uid})
            return Reply("已更新。")
        operations = {"stopok": lambda: bot.stop(job_id), "focus": lambda: bot.focus_browser(job_id)}
        if action not in operations:
            return Reply("看不懂這個按鈕。")
        try:
            result = await asyncio.to_thread(operations[action])
        except BotError as exc:
            return Reply(_clip(redact(exc.message), 500))
        except Exception:
            logger.exception("Discord 遙控：%s %s 失敗", action, uid)
            return Reply("動作失敗，請看派遣板的紀錄。")
        await self.sync(io, force={uid})
        if action == "focus":
            return Reply(_clip(redact((result or {}).get("message") or "已把 Chrome 叫到前面。"), 500))
        return Reply(f"已要求停止{label}的這個任務。")


# ---------- discord.py 的那一層 ----------

class DiscordRemote:
    """在背景執行緒跑 Discord 連線。start() 之後，hub 的提醒會交給它。"""

    def __init__(self, bots: list, config: RemoteConfig, store_path: Path):
        self.config = config
        self.core = RemoteCore(bots, CardStore(store_path), owner_id=config.owner_id)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.client = None
        self.channel = None
        self.thread: threading.Thread | None = None
        self.error = ""

    # 給派遣板看的狀態
    def online(self) -> bool:
        client = self.client
        return bool(client is not None and self.channel is not None and client.is_ready() and not client.is_closed())

    def state(self) -> dict:
        return {"configured": True, "online": self.online(), "error": self.error}

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="discord-remote", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        hub.detach(self._sink)
        if self.loop is not None and self.client is not None:
            asyncio.run_coroutine_threadsafe(self.client.close(), self.loop)

    # hub 的 sink：別的執行緒呼叫，不能等 Discord。在線就收下，交給自己的 loop 去送。
    def _sink(self, alert: hub.Alert) -> bool:
        if not self.online() or self.loop is None:
            return False
        asyncio.run_coroutine_threadsafe(self.core.deliver(self, alert), self.loop)
        return True

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:
            self.error = type(exc).__name__
            logger.exception("Discord 遙控停止了")
        finally:
            hub.detach(self._sink)

    async def _main(self) -> None:
        import discord

        self.loop = asyncio.get_running_loop()
        intents = discord.Intents.none()
        intents.guilds = True                    # 只為了認得頻道；按鈕不需要任何 intent
        client = discord.Client(intents=intents)
        self.client = client
        poller: list[asyncio.Task] = []

        @client.event
        async def on_ready():
            try:
                self.channel = client.get_channel(self.config.channel_id) or await client.fetch_channel(
                    self.config.channel_id)
            except discord.DiscordException:
                self.error = "找不到 DISCORD_REMOTE_CHANNEL_ID 這個頻道，或 Bot 沒有權限看它"
                logger.error("Discord 遙控：%s", self.error)
                return
            self.error = ""
            hub.attach(self._sink)
            logger.info("Discord 遙控已上線：%s", client.user)
            if not poller or poller[0].done():
                poller[:] = [asyncio.create_task(self._poll())]

        @client.event
        async def on_disconnect():
            # 斷線期間提醒改走 Webhook；重新連上（on_ready / on_resumed）再接回來。
            hub.detach(self._sink)

        @client.event
        async def on_resumed():
            if self.channel is not None:
                hub.attach(self._sink)

        @client.event
        async def on_interaction(interaction: discord.Interaction):
            if interaction.type != discord.InteractionType.component:
                return
            value = str((interaction.data or {}).get("custom_id", ""))
            if not value.startswith(PREFIX + ":"):
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                reply = await self.core.handle(self, str(interaction.user.id), value)
            except Exception:
                logger.exception("Discord 遙控：按鈕處理失敗")
                reply = Reply("動作失敗，請看派遣板的紀錄。")
            kwargs = {"ephemeral": True}
            if reply.buttons:
                kwargs["view"] = self._view(reply.buttons)
            await interaction.followup.send(reply.text, **kwargs)

        try:
            await client.start(self.config.token)
        except discord.LoginFailure:
            self.error = "DISCORD_BOT_TOKEN 不對，Discord 拒絕登入"
            logger.error("Discord 遙控：%s", self.error)
        finally:
            for task in poller:
                task.cancel()
            if not client.is_closed():
                await client.close()

    async def _poll(self) -> None:
        while True:
            try:
                await self.core.sync(self)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Discord 遙控：更新狀態卡失敗")
            await asyncio.sleep(POLL_SECONDS)

    # --- RemoteIO ---

    @staticmethod
    def _view(buttons):
        import discord

        styles = {"primary": discord.ButtonStyle.primary, "secondary": discord.ButtonStyle.secondary,
                  "success": discord.ButtonStyle.success, "danger": discord.ButtonStyle.danger}
        view = discord.ui.View(timeout=None)
        for button in buttons:
            view.add_item(discord.ui.Button(custom_id=button.custom_id, label=_clip(button.label, 80),
                                            style=styles.get(button.style, discord.ButtonStyle.secondary)))
        return view

    def _kwargs(self, message: Message) -> dict:
        import discord

        return {"embed": discord.Embed.from_dict(message.embed),
                "view": self._view(message.buttons) if message.buttons else None,
                "allowed_mentions": discord.AllowedMentions(
                    everyone=False, roles=False, replied_user=False,
                    users=[discord.Object(int(message.mention))] if message.mention else False)}

    async def send(self, message: Message, reply_to: int | None = None) -> int:
        import discord

        kwargs = self._kwargs(message)
        if kwargs["view"] is None:
            kwargs.pop("view")
        if reply_to:
            kwargs["reference"] = discord.MessageReference(message_id=reply_to, channel_id=self.channel.id,
                                                           fail_if_not_exists=False)
        sent = await self.channel.send(content=message.content or None, silent=message.silent, **kwargs)
        return sent.id

    async def edit(self, message_id: int, message: Message) -> bool:
        import discord

        try:
            await self.channel.get_partial_message(message_id).edit(content=message.content or None,
                                                                    **self._kwargs(message))
            return True
        except discord.NotFound:
            return False


def start(bots: list, root: Path) -> DiscordRemote | None:
    """設定齊全就啟動 Discord 遙控；沒設 Bot Token 或頻道就回 None（提醒照舊走 Webhook）。"""
    config = load_config(root)
    if not config.ready:
        return None
    try:
        import discord  # noqa: F401
    except ImportError:
        logger.warning("沒有安裝 discord.py，Discord 遙控不會啟動")
        return None
    remote = DiscordRemote(bots, config, root / "discord-remote.local.json")
    remote.start()
    return remote
