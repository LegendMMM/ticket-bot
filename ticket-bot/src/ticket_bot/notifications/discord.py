"""Discord Webhook 通知"""

from __future__ import annotations

import logging

import httpx

from ticket_bot.notifications import hub

logger = logging.getLogger(__name__)


async def send_discord(
    webhook_url: str,
    event_name: str,
    url: str = "",
    status: str = "搶票成功",
    platform: str = "tixcraft",
    mention_user_id: str = "",
    details: str = "",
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
        alert = hub.Alert(platform=key or hub.PLATFORM_KEYS[platform], job_id=job_id,
                          kind=hub.classify(status), title=str(event_name or ""), status=str(status or ""),
                          details=str(details or "")[:2500], url=str(url or ""))
        if hub.publish(alert):
            return True
    if not webhook_url:
        return False
    color = 0x00C851 if status == "搶票成功" else 0x03B2F8
    display_status = (
        "已抵達確認訂單頁（待手動完成）"
        if platform in {"showtimes", "vieshow"} and status == "搶票成功" else status
    )

    description = f"狀態：**{status}**"
    if url:
        description += f"\n[前往購票]({url})"
    if status == "搶票成功" and platform == "showtimes":
        description = "狀態：**已抵達確認訂單頁**\n尚未送出最終訂單或付款，請回到秀泰確認。"
        if url:
            description += f"\n[前往購票]({url})"
    elif status == "搶票成功" and platform == "vieshow":
        description = "狀態：**已抵達訂單確認頁**\n尚未付款，請立即回到該任務的威秀瀏覽器完成後續步驟。付款期限以網站倒數為準。"
        if url:
            description += f"\n[購票頁面]({url})（請優先使用原接手視窗）"
    elif status == "搶票成功":
        description += "\n\n請在 10 分鐘內完成付款！"
    if details:
        description += "\n\n" + str(details)[:2500]

    payload = {
        "username": "Ticket Bot",
        "embeds": [
            {
                "title": event_name,
                "description": description,
                "color": color,
                "fields": [
                    {"name": "平台", "value": platform, "inline": True},
                    {"name": "狀態", "value": display_status, "inline": True},
                ],
            }
        ],
    }
    mention_id = str(mention_user_id or "").strip()
    if mention_id.isdigit():
        payload["content"] = f"<@{mention_id}>"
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
