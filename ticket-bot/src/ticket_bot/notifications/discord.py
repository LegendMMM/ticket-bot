"""Discord Webhook 通知"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx

from ticket_bot.notifications import hub

logger = logging.getLogger(__name__)

PLATFORM_NAMES = {"vieshow": "威秀", "showtimes": "秀泰", "miramar": "美麗華", "tixcraft": "拓元"}
SUCCESS = "搶票成功"


def _guidance(platform: str, status: str) -> str:
    """搶票成功時告訴使用者下一步；其他狀態不多說。"""
    if status != SUCCESS:
        return ""
    if platform == "showtimes":
        return "尚未送出最終訂單或付款，請回秀泰確認。"
    if platform == "vieshow":
        return "尚未付款，請立即回該任務的威秀瀏覽器完成，期限以網站倒數為準。"
    return "請在 10 分鐘內完成付款！"


async def send_discord(
    webhook_url: str,
    event_name: str,
    url: str = "",
    status: str = SUCCESS,
    platform: str = "tixcraft",
    mention_user_id: str = "",
    details: str = "",
    job_name: str = "",
    cinema: str = "",
    *,
    job: str = "",
    test: bool = False,
) -> bool:
    """發送 Discord Rich Embed 通知。

    影城 BOT 的提醒在遙控 Bot 在線時交給它（見 hub）；job 是 "s:default" 這種任務代號，
    沒給就用 hub.current_job。test=True 的測試訊息一律走 Webhook。
    """
    if not test and platform in hub.PLATFORM_KEYS and hub.active():
        key, job_id = hub.split_job(job or hub.current_job.get())
        def fallback() -> bool:
            return asyncio.run(send_discord(webhook_url, event_name, url, status, platform, mention_user_id,
                                            details, job_name, cinema, test=True))

        alert = hub.Alert(platform=key or hub.PLATFORM_KEYS[platform], job_id=job_id,
                          kind=hub.classify(status), title=str(event_name or ""), status=str(status or ""),
                          details=str(details or "")[:2500], url=str(url or ""),
                          cinema=str(cinema or "").strip()[:60], fallback=fallback if webhook_url else None)
        if hub.publish(alert):
            return True
    if not webhook_url:
        return False
    success = status == SUCCESS
    platform_name = PLATFORM_NAMES.get(platform, platform)
    display_status = (
        "已到確認訂單頁（待手動完成）"
        if platform in {"showtimes", "vieshow"} and success else status
    )

    lines = [_guidance(platform, status), str(details or "").strip()[:2500]]
    if url:
        hint = "（優先用原接手視窗）" if platform == "vieshow" and success else ""
        lines.append(f"[前往購票]({url}){hint}")

    place = str(cinema or "").strip()[:60]
    fields = [
        {"name": "影城", "value": place} if place else {"name": "平台", "value": platform_name},
        {"name": "狀態", "value": display_status[:1024]},
    ]
    job = str(job_name or "").strip()
    if job:
        fields.append({"name": "任務", "value": job[:100]})
    for item in fields:
        item["inline"] = True

    payload = {
        "embeds": [
            {
                "title": str(event_name)[:256],
                "description": "\n\n".join(line for line in lines if line),
                "color": 0x00C851 if success else 0x03B2F8,
                "fields": fields,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ],
    }
    mention_id = str(mention_user_id or "").strip()
    if mention_id.isdigit():
        # 手機推播只看得到 content，所以 ping 時順便帶一行摘要。
        summary = "｜".join(part for part in (place or platform_name, job, display_status) if part)
        payload["content"] = f"<@{mention_id}> {summary[:300]}"
        payload["allowed_mentions"] = {
            "parse": [],
            "users": [mention_id],
        }

    async with httpx.AsyncClient() as client:
        resp = await client.post(webhook_url, json=payload, timeout=10)
        if resp.status_code in (200, 204):
            logger.info("Discord 通知已發送")
            return True
        else:
            logger.error("Discord 發送失敗: %s %s", resp.status_code, resp.text)
            return False
