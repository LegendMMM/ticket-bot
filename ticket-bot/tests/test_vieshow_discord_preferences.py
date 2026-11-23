import json
import httpx

import pytest

from ticket_bot.config import EventConfig
from ticket_bot.notifications.discord import send_discord
from ticket_bot.web.notifications import NotificationService


@pytest.mark.asyncio
async def test_preferences_persist_and_disable_all_sends(tmp_path):
    calls = []

    async def sender(**kwargs):
        calls.append(kwargs)
        return True

    def create():
        return NotificationService(tmp_path / ".env", "https://discord.com/api/webhooks/test", sender, lambda *args: None)

    service = create()
    service.save_preferences({"enabled": True, "mention_user_id": "123456789012345678"})
    event = EventConfig(name="任務 2", platform="vieshow", url="https://example.com", ticket_count=2)
    assert await service.notify_success(event, details="A排 3號")
    assert calls[0]["mention_user_id"] == "123456789012345678"
    assert "A排 3號" in calls[0]["details"]
    service.save_preferences({"enabled": False, "mention_user_id": ""})
    restored = create()
    assert not await restored.notify_success(event)
    with pytest.raises(ValueError):
        await restored.configure(service.webhook)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_vieshow_embed_describes_unpaid_confirmation(httpx_mock):
    url = "https://discord.com/api/webhooks/test"
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(204)
    httpx_mock.add_callback(handler, url=url)
    assert await send_discord(url, "任務 2", platform="vieshow", mention_user_id="123456789012345678", details="A排 3號")
    payload = json.loads(requests[0].content)
    text = payload["embeds"][0]["description"]
    assert "尚未付款" in text and "A排 3號" in text
    assert "10 分鐘" not in text
    assert payload["allowed_mentions"] == {"parse": [], "users": ["123456789012345678"]}
