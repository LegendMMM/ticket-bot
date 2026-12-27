"""Private Discord settings and one-shot, unpaid-status Miramar notifications."""

from __future__ import annotations

from collections.abc import Mapping
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading

import httpx

from ticket_bot.miramar_takeover.models import canonical_ticket_url
from ticket_bot.notifications import hub

ENV_PATH = Path(__file__).resolve().parents[1] / "showtimes_bot" / ".env"
TERMINAL = frozenset({"awaiting_payment", "login_required", "needs_attention", "error", "timed_out"})
_WEBHOOK = re.compile(
    r"https://(?:discord(?:app)?\.com|canary\.discord\.com|ptb\.discord\.com)"
    r"/api/webhooks/[0-9]{1,20}/[A-Za-z0-9_-]{1,200}"
)
_LOG_WEBHOOK = re.compile(
    r"https://(?:discord(?:app)?\.com|canary\.discord\.com|ptb\.discord\.com)"
    r"/api/webhooks/[^\s\"'<>]+",
    re.IGNORECASE,
)
_MENTION = re.compile(r"[0-9]{1,20}")
_FIELDS = {"enabled", "mention_enabled", "webhook_url"}
# 美麗華的狀態 → 通知中樞的種類（見 ticket_bot.notifications.hub）。
_KINDS = {"awaiting_payment": "handoff", "login_required": "attention", "needs_attention": "attention",
          "error": "error", "timed_out": "error"}
_LABELS = {
    "awaiting_payment": "付款畫面已核對，請手動付款（尚未付款）",
    "login_required": "需要登入，請回專用 Chrome 接手",
    "needs_attention": "需要人工處理，請檢查原瀏覽器",
    "error": "任務異常停止",
    "timed_out": "等待已逾時，未完成購票",
}


class _WebhookLogFilter(logging.Filter):
    """httpx logs the full request URL at INFO, including the webhook token."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _LOG_WEBHOOK.sub("<redacted-discord-webhook>", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


def _redact_httpx_logging() -> None:
    logger = logging.getLogger("httpx")
    if not any(isinstance(item, _WebhookLogFilter) for item in logger.filters):
        logger.addFilter(_WebhookLogFilter())


def _text(value, limit: int = 200) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return str(value).strip()[:limit]


def _valid_webhook(value: str) -> bool:
    return bool(_WEBHOOK.fullmatch(value))


class DiscordNotifier:
    def __init__(self, settings_path: Path, env_path: Path = ENV_PATH):
        self.settings_path = Path(settings_path)
        self.env_path = Path(env_path)
        self._lock = threading.RLock()
        # 這個 notifier 屬於哪個任務（"m:default"）；由 web_app.Controller 設定。
        self.job_ref = ""
        _redact_httpx_logging()

    def _overrides(self) -> dict:
        if not self.settings_path.is_file():
            return {}
        values = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
        if not isinstance(values, dict) or set(values) - _FIELDS:
            raise ValueError("通知設定格式錯誤。")
        for key in ("enabled", "mention_enabled"):
            if key in values and type(values[key]) is not bool:
                raise ValueError("通知開關格式錯誤。")
        if "webhook_url" in values:
            webhook = values["webhook_url"]
            if not isinstance(webhook, str) or (webhook and not _valid_webhook(webhook)):
                raise ValueError("通知目的地格式錯誤。")
        return values

    def _settings(self) -> dict:
        with self._lock:
            shared = {}
            if self.env_path.is_file():
                for line in self.env_path.read_text(encoding="utf-8-sig").splitlines():
                    key, separator, value = line.partition("=")
                    if separator and key.strip() in {"DISCORD_WEBHOOK_URL", "DISCORD_MENTION_USER_ID", "DISCORD_ENABLED", "DISCORD_MENTION_ENABLED"}:
                        value = value.strip()
                        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                            value = value[1:-1]
                        shared[key.strip()] = value
            local = self._overrides()
            webhook = local.get("webhook_url") or shared.get("DISCORD_WEBHOOK_URL", "")
            mention = shared.get("DISCORD_MENTION_USER_ID", "")
            mention = mention if _MENTION.fullmatch(mention) else ""
            enabled = local.get("enabled", shared.get("DISCORD_ENABLED", "true").lower() in {"true", "1", "yes", "on"})
            mention_enabled = local.get("mention_enabled", shared.get("DISCORD_MENTION_ENABLED", "true").lower() in {"true", "1", "yes", "on"})
            return {
                "webhook": webhook if _valid_webhook(webhook) else "",
                "enabled": enabled,
                "mention": mention if mention_enabled else "",
                "source": "美麗華獨立設定" if local.get("webhook_url") else "秀泰共用設定",
            }

    def public_status(self) -> dict:
        try:
            settings = self._settings()
            return {"configured": bool(settings["webhook"]), "enabled": settings["enabled"],
                    "mention_enabled": bool(settings["mention"]), "source": settings["source"]}
        except Exception:
            return {"configured": False, "enabled": False, "mention_enabled": False, "source": "設定讀取失敗"}

    def configure(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) - (_FIELDS | {"clear_webhook"}):
            raise ValueError("通知設定包含不支援的欄位。")
        for key in ("enabled", "mention_enabled", "clear_webhook"):
            if key in payload and type(payload[key]) is not bool:
                raise ValueError("通知開關必須為布林值。")
        webhook = payload.get("webhook_url", "")
        if not isinstance(webhook, str):
            raise ValueError("Webhook 必須為文字。")
        webhook = webhook.strip()
        if webhook and not _valid_webhook(webhook):
            raise ValueError("請輸入 Discord 官方 Webhook 網址。")
        if webhook and payload.get("clear_webhook"):
            raise ValueError("不能同時新增與清除 Webhook。")
        with self._lock:
            try:
                local = self._overrides()
            except (ValueError, OSError) as exc:
                raise ValueError("無法讀取通知設定，請檢查本機設定檔。") from exc
            for key in ("enabled", "mention_enabled"):
                if key in payload:
                    local[key] = payload[key]
            if payload.get("clear_webhook"):
                local.pop("webhook_url", None)
            elif webhook:
                local["webhook_url"] = webhook
            temporary = None
            try:
                self.settings_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.settings_path.parent, suffix=".tmp", delete=False) as output:
                    temporary = Path(output.name)
                    json.dump(local, output, ensure_ascii=False, indent=2)
                os.replace(temporary, self.settings_path)
            except OSError as exc:
                raise ValueError("無法儲存本機通知設定。") from exc
            finally:
                if temporary and temporary.is_file():
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
            return self.public_status()

    @staticmethod
    def _payload(config, result: dict, settings: dict, test: bool) -> dict:
        if not isinstance(config, Mapping):
            config = config.to_dict()
        details = result.get("details")
        details = details if isinstance(details, Mapping) else {}
        seats = details.get("seats", details.get("confirmed_seats", []))
        seats = "、".join(_text(seat, 16) for seat in seats[:6]) if isinstance(seats, (list, tuple)) else ""
        label = "Discord 測試通知（沒有執行訂票）" if test else _LABELS[result["status"]]
        lines = [
            f"狀態：**{label}**",
            f"電影：{_text(details.get('movie')) or '未確認'}",
            f"影城：{_text(details.get('cinema'), 80) or '未確認'}｜影廳：{_text(details.get('auditorium'), 100) or '未確認'}",
            f"版本：{_text(details.get('format'), 80) or '未確認'}",
            f"場次：{_text(details.get('date'), 40) or '未確認'} {_text(details.get('time'), 40)}",
            f"票種：{_text(config.get('ticket_type'), 120) or '未確認'}｜張數：{_text(config.get('ticket_count'), 3) or '未確認'}",
            f"座位：{seats or '未確認，請查看原瀏覽器'}",
            "尚未付款；確認送出或頁面轉址均不代表購票成功。",
            "請回美麗華專用 Chrome 核對並接手，購票結果與付款期限以官網為準。",
        ]
        amount = _text(details.get("amount"), 40)
        if amount:
            if isinstance(details["amount"], (int, float)):
                amount = "NT$" + amount
            lines.insert(7, f"金額：{amount}")
        try:
            target = canonical_ticket_url(details.get("target_url") or config.get("target_url", ""))
        except (TypeError, ValueError, AttributeError):
            target = ""
        if target:
            lines.append(f"[場次資料]({target})（請優先使用原專用 Chrome）")
        payload = {
            "allowed_mentions": {"parse": []},
            "embeds": [{
                "title": "美麗華 Discord 測試通知" if test else (_text(details.get("movie")) or "美麗華訂票通知"),
                "description": (("任務：" + _text(config.get("job_name"), 60) + "\n") if config.get("job_name") else "") + "\n".join(lines), "color": 0x03B2F8,
                "fields": [{"name": "平台", "value": "美麗華影城", "inline": True}],
            }],
        }
        if settings["mention"]:
            payload["content"] = f"<@{settings['mention']}>"
            payload["allowed_mentions"]["users"] = [settings["mention"]]
        return payload

    def _publish(self, config, result: dict, settings: dict) -> bool:
        """Discord 遙控 Bot 在線：交給它接到任務的狀態卡底下。"""
        embed = self._payload(config, result, {**settings, "mention": ""}, False)["embeds"][0]
        platform, job_id = hub.split_job(self.job_ref)
        return hub.publish(hub.Alert(
            platform=platform or "m", job_id=job_id, kind=_KINDS.get(result["status"], "attention"),
            title=embed["title"], status=_LABELS[result["status"]], details=embed["description"],
            fallback=(lambda: self.deliver(config, result, via_remote=False) == "sent")
            if settings["webhook"] else None))

    def deliver(self, config, result: dict, test: bool = False, *, via_remote: bool = True) -> str:
        try:
            if not test and result.get("status") not in TERMINAL:
                return "disabled"
            settings = self._settings()
            if not settings["enabled"]:
                return "disabled"
            if via_remote and not test and hub.active() and self._publish(config, result, settings):
                return "sent"
            if not settings["webhook"]:
                return "not_configured"
            payload = self._payload(config, result, settings, test)
            # Exactly one request. No redirects, retries, response bodies, or
            # transport exceptions are exposed in status or application logs.
            with httpx.Client(timeout=10, follow_redirects=False) as client:
                response = client.post(settings["webhook"], json=payload)
            return "sent" if response.status_code in {200, 204} else "failed"
        except Exception:
            return "failed"
