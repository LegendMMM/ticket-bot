"""Discord configuration and delivery; no booking or Flask dependencies."""
from __future__ import annotations

from pathlib import Path
import json
import re
import threading

from ticket_bot.notifications import hub
from ticket_bot.web.storage import atomic_write

_WEBHOOK = re.compile(r"https://(?:discord(?:app)?\.com|canary\.discord\.com|ptb\.discord\.com)/api/webhooks/[^\s\"'<>]+", re.I)
_ENV_LOCK = threading.RLock()


def redact(text: object, secrets=()) -> str:
    value = _WEBHOOK.sub("[Discord Webhook 已隱藏]", str(text))
    for secret in secrets:
        if secret:
            value = value.replace(str(secret), "[已隱藏]")
    return value


def _is_discord_webhook_url(value: str) -> bool:
    return bool(_WEBHOOK.fullmatch(value.strip()))


def _load_discord_webhook_url(env_path: Path) -> str:
    with _ENV_LOCK:
        if not env_path.exists():
            return ""
        for line in env_path.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "DISCORD_WEBHOOK_URL":
                return value.strip().strip('"').strip("'")
    return ""


def _persist_discord_webhook_url(webhook_url: str, env_path: Path) -> None:
    with _ENV_LOCK:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        updated, replaced = [], False
        for line in lines:
            if line.partition("=")[0].strip() == "DISCORD_WEBHOOK_URL":
                if not replaced:
                    updated.append(f"DISCORD_WEBHOOK_URL={webhook_url}")
                    replaced = True
            else:
                updated.append(line)
        if not replaced:
            updated.append(f"DISCORD_WEBHOOK_URL={webhook_url}")
        atomic_write(env_path, "\n".join(updated) + "\n")


class NotificationService:
    def __init__(self, env_path: Path, webhook: str, sender, persist):
        self.env_path = env_path
        self._webhook = webhook
        self.sender = sender
        self.persist = persist
        self.lock = threading.RLock()
        self.configure_lock = threading.Lock()
        self.preferences_path = env_path.parent / "vieshow-discord.local.json"
        self.enabled = True
        self.mention_user_id = ""
        # Reuse only the intended notification recipient, never ShowTimes login data.
        for source in (env_path, env_path.parent / "showtimes_bot" / ".env"):
            if source.exists():
                for line in source.read_text(encoding="utf-8").splitlines():
                    key, _, value = line.partition("=")
                    value = value.strip().strip('"').strip("'")
                    if key.strip() == "DISCORD_MENTION_USER_ID" and value.isdigit():
                        self.mention_user_id = value
                if self.mention_user_id:
                    break
        if self.preferences_path.exists():
            preferences = json.loads(self.preferences_path.read_text(encoding="utf-8"))
            self.enabled = preferences.get("enabled", True) is True
            self.mention_user_id = str(preferences.get("mention_user_id", ""))

    def preferences(self):
        with self.lock:
            return {"enabled": self.enabled, "mention_user_id": self.mention_user_id}

    def save_preferences(self, data):
        enabled = data.get("enabled")
        mention = str(data.get("mention_user_id", "")).strip()
        if not isinstance(enabled, bool) or (mention and (not mention.isdigit() or not 15 <= len(mention) <= 22)):
            raise ValueError("請指定通知開關及有效的 Discord 使用者 ID")
        with self.lock:
            atomic_write(self.preferences_path, json.dumps({"enabled": enabled, "mention_user_id": mention}))
            self.enabled, self.mention_user_id = enabled, mention
            return self.preferences()

    @property
    def webhook(self) -> str:
        with self.lock:
            return self._webhook

    @property
    def can_deliver(self) -> bool:
        """有地方送：設了 Webhook，或 Discord 遙控 Bot 在線。"""
        return bool(self.webhook) or hub.active()

    def use_webhook(self, value: str) -> None:
        if value and not _is_discord_webhook_url(value):
            raise ValueError("請輸入有效的 Discord Webhook URL")
        with self.lock:
            self._webhook = value

    async def configure(self, value: str) -> bool:
        if not self.enabled:
            raise ValueError("Discord 通知目前已關閉，請先開啟再傳送測試")
        if not _is_discord_webhook_url(value):
            raise ValueError("請輸入有效的 Discord Webhook URL")
        # HTTP requests each own a separate loop; serialize writes with a thread lock.
        with self.configure_lock:
            sent = await self.sender(webhook_url=value, event_name="VieShow seat monitor",
                                     url="http://127.0.0.1:5000", status="Discord 通知測試（非搶票成功）", platform="vieshow",
                                     mention_user_id=self.mention_user_id, test=True)
            if sent:
                self.persist(value, self.env_path)
                self.use_webhook(value)
            return bool(sent)

    async def notify_blocked(self, event, reason="", cinema="") -> bool:
        webhook = self.webhook
        if not self.can_deliver or not self.enabled:
            return False
        request_details = (
            f"指定場次：{event.date_keyword or '目前頁面'}\n原因：{reason or '阻擋／驗證頁'}\n"
            "機器人已停止重整，請到瀏覽器手動處理後重新開始。"
        )
        return bool(await self.sender(webhook_url=webhook, event_name=event.name,
                                      url=event.url, status="被威秀阻擋，已停止", platform="vieshow",
                                      mention_user_id=self.mention_user_id, details=request_details,
                                      cinema=cinema))

    async def notify_attention(self, event, status, details="", cinema="") -> bool:
        """A run needs a human but keeps going (e.g. VieShow rejected the seat choice)."""
        webhook = self.webhook
        if not self.can_deliver or not self.enabled:
            return False
        request_details = f"指定場次：{event.date_keyword or '目前頁面'}\n{details}".strip()
        return bool(await self.sender(webhook_url=webhook, event_name=event.name,
                                      url=event.url, status=status, platform="vieshow",
                                      mention_user_id=self.mention_user_id, details=request_details,
                                      cinema=cinema))

    async def notify_success(self, event, details="", cinema="") -> bool:
        webhook = self.webhook
        if not self.can_deliver or not self.enabled:
            return False
        request_details = f"指定場次：{event.date_keyword or '目前頁面'}\n票數：{event.ticket_count}\n{details}"
        return bool(await self.sender(webhook_url=webhook, event_name=event.name,
                                      url=event.url, status="搶票成功", platform="vieshow",
                                      mention_user_id=self.mention_user_id, details=request_details,
                                      cinema=cinema))
