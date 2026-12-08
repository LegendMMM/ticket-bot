"""notifications 模組測試"""

import pytest
import httpx

from ticket_bot.notifications.telegram import send_telegram
from ticket_bot.notifications.discord import send_discord


@pytest.mark.asyncio
async def test_telegram_success(httpx_mock):
    """Telegram 發送成功"""
    httpx_mock.add_response(url__regex=r".*api\.telegram\.org.*", status_code=200)

    await send_telegram(
        bot_token="test-token",
        chat_id="123",
        event_name="測試活動",
        url="https://example.com",
        status="搶票成功",
    )
    # 不拋例外即為成功


@pytest.mark.asyncio
async def test_telegram_failure(httpx_mock):
    """Telegram 發送失敗（不拋例外，只 log）"""
    httpx_mock.add_response(url__regex=r".*api\.telegram\.org.*", status_code=400, text="Bad Request")

    await send_telegram(
        bot_token="bad-token",
        chat_id="123",
        event_name="測試",
        status="搶票失敗",
    )


@pytest.mark.asyncio
async def test_discord_success(httpx_mock):
    """Discord 發送成功"""
    httpx_mock.add_response(url="https://discord.com/api/webhooks/test", status_code=204)

    await send_discord(
        webhook_url="https://discord.com/api/webhooks/test",
        event_name="測試活動",
        url="https://example.com",
        status="搶票成功",
    )


@pytest.mark.asyncio
async def test_discord_returns_true_for_success(httpx_mock):
    httpx_mock.add_response(url="https://discord.com/api/webhooks/result", status_code=204)

    sent = await send_discord(
        webhook_url="https://discord.com/api/webhooks/result",
        event_name="VieShow monitor",
    )

    assert sent is True


@pytest.mark.asyncio
async def test_discord_returns_false_for_failure(httpx_mock):
    httpx_mock.add_response(url="https://discord.com/api/webhooks/result", status_code=500)

    sent = await send_discord(
        webhook_url="https://discord.com/api/webhooks/result",
        event_name="VieShow monitor",
    )

    assert sent is False


@pytest.mark.asyncio
async def test_discord_embed_fields(httpx_mock):
    """Discord embed 包含正確欄位"""
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    httpx_mock.add_callback(handler, url="https://discord.com/api/webhooks/test")

    await send_discord(
        webhook_url="https://discord.com/api/webhooks/test",
        event_name="演唱會",
        status="搶票成功",
        platform="tixcraft",
    )

    assert len(requests) == 1
    import json
    body = json.loads(requests[0].content)
    assert "username" not in body  # 用 webhook 自己設定的名稱
    assert body["embeds"][0]["title"] == "演唱會"
    fields = {f["name"]: f["value"] for f in body["embeds"][0]["fields"]}
    assert fields["平台"] == "拓元"
    assert fields["狀態"] == "搶票成功"


@pytest.mark.asyncio
async def test_discord_mentions_only_the_requested_user(httpx_mock):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    httpx_mock.add_callback(handler, url="https://discord.com/api/webhooks/mention")

    await send_discord(
        webhook_url="https://discord.com/api/webhooks/mention",
        event_name="ShowTimes monitor",
        platform="showtimes",
        mention_user_id="123456789012345678",
    )

    import json
    body = json.loads(requests[0].content)
    assert body["content"] == "<@123456789012345678> 秀泰｜已到確認訂單頁（待手動完成）"
    assert body["allowed_mentions"] == {
        "parse": [],
        "users": ["123456789012345678"],
    }


@pytest.mark.asyncio
async def test_showtimes_completion_details_do_not_claim_payment(httpx_mock):
    import json
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    httpx_mock.add_callback(handler, url="https://discord.com/api/webhooks/details")
    await send_discord(
        "https://discord.com/api/webhooks/details", "電影活動",
        platform="showtimes", details="場次：19:00\n選取座位：4排8號",
    )
    body = json.loads(requests[0].content)
    description = body["embeds"][0]["description"]
    assert "4排8號" in description
    assert "尚未送出最終訂單或付款" in description


@pytest.mark.asyncio
async def test_discord_adds_job_time_and_push_summary(httpx_mock):
    import json
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    httpx_mock.add_callback(handler, url="https://discord.com/api/webhooks/summary")
    await send_discord(
        "https://discord.com/api/webhooks/summary", "電影活動", status="搶票警告：座位被搶走",
        platform="showtimes", mention_user_id="123456789012345678", job_name="任務 2",
    )
    body = json.loads(requests[0].content)
    embed = body["embeds"][0]
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields == {"平台": "秀泰", "狀態": "搶票警告：座位被搶走", "任務": "任務 2"}
    assert embed["timestamp"]
    assert body["content"] == "<@123456789012345678> 秀泰｜任務 2｜搶票警告：座位被搶走"
    assert "狀態：" not in embed["description"]


@pytest.mark.asyncio
async def test_discord_cinema_replaces_platform_field(httpx_mock):
    import json
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    httpx_mock.add_callback(handler, url="https://discord.com/api/webhooks/cinema")
    await send_discord(
        "https://discord.com/api/webhooks/cinema", "電影活動", platform="vieshow",
        mention_user_id="123456789012345678", cinema="信義威秀",
    )
    body = json.loads(requests[0].content)
    fields = {f["name"]: f["value"] for f in body["embeds"][0]["fields"]}
    assert fields["影城"] == "信義威秀" and "平台" not in fields
    assert body["content"].startswith("<@123456789012345678> 信義威秀｜")
