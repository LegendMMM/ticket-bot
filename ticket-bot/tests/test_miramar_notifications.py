from __future__ import annotations

import json
import logging

import pytest

from miramar_bot import notifications
from miramar_bot.notifications import DiscordNotifier

WEBHOOK = "https://discord.com/api/webhooks/123/test-token"
OTHER_WEBHOOK = "https://discord.com/api/webhooks/321/local-token"
TARGET = "https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203"
CONFIG = {"target_url": TARGET, "ticket_type": "活動票", "ticket_count": 2}
RESULT = {"status": "awaiting_payment", "details": {"movie": "測試電影", "date": "2026-09-28", "time": "18:30", "seats": ["G12", "G13"]}}


@pytest.fixture(autouse=True)
def prohibit_network(monkeypatch):
    def forbidden(**kwargs):
        pytest.fail("Notification tests must never connect to Discord")
    monkeypatch.setattr(notifications.httpx, "Client", forbidden)


@pytest.fixture
def notifier(tmp_path):
    env_path = tmp_path / "showtimes.env"
    env_path.write_text(f"DISCORD_WEBHOOK_URL={WEBHOOK}\nDISCORD_MENTION_USER_ID=456\n", encoding="utf-8")
    return DiscordNotifier(tmp_path / "miramar-settings.json", env_path)


def capture_delivery(monkeypatch, response_code=204):
    calls = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs == {"timeout": 10, "follow_redirects": False}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, json):
            calls.append((url, json))
            return type("Response", (), {"status_code": response_code})()

    monkeypatch.setattr(notifications.httpx, "Client", Client)
    return calls


def test_inherits_showtimes_destination_without_public_secrets(notifier):
    assert notifier.public_status() == {"configured": True, "enabled": True, "mention_enabled": True, "source": "秀泰共用設定"}
    assert not notifier.settings_path.exists()
    assert WEBHOOK not in str(notifier.public_status())
    assert "456" not in str(notifier.public_status())


def test_persists_independent_switches_without_changing_shared_env(notifier):
    original = notifier.env_path.read_bytes()
    assert not notifier.configure({"enabled": False, "mention_enabled": False})["enabled"]
    assert notifier.env_path.read_bytes() == original
    reloaded = DiscordNotifier(notifier.settings_path, notifier.env_path)
    assert reloaded.public_status() == {"configured": True, "enabled": False, "mention_enabled": False, "source": "秀泰共用設定"}
    assert reloaded.deliver(CONFIG, RESULT) == "disabled"
    assert json.loads(notifier.settings_path.read_text(encoding="utf-8")) == {"enabled": False, "mention_enabled": False}


def test_webhook_override_blank_preserves_and_clear_restores_shared(notifier, monkeypatch):
    original = notifier.env_path.read_bytes()
    assert notifier.configure({"webhook_url": OTHER_WEBHOOK, "mention_enabled": False})["source"] == "美麗華獨立設定"
    notifier.configure({"webhook_url": "  "})
    calls = capture_delivery(monkeypatch)
    assert notifier.deliver(CONFIG, RESULT) == "sent"
    assert calls[-1][0] == OTHER_WEBHOOK
    assert "content" not in calls[-1][1]
    state = notifier.configure({"clear_webhook": True})
    assert state == {"configured": True, "enabled": True, "mention_enabled": False, "source": "秀泰共用設定"}
    assert notifier.deliver(CONFIG, RESULT) == "sent"
    assert calls[-1][0] == WEBHOOK
    assert "webhook_url" not in json.loads(notifier.settings_path.read_text(encoding="utf-8"))
    assert notifier.env_path.read_bytes() == original


@pytest.mark.parametrize("payload", [
    {"enabled": "true"}, {"enabled": 1}, {"mention_enabled": 0}, {"clear_webhook": "false"},
    {"webhook_url": None}, {"webhook_url": WEBHOOK, "clear_webhook": True},
    {"mention_user_id": "777"}, {"env_path": "other.env"}, [],
])
def test_invalid_configuration_is_atomic_and_never_echoes_secret(notifier, payload):
    notifier.configure({"enabled": False})
    before = notifier.settings_path.read_bytes()
    with pytest.raises(ValueError) as caught:
        notifier.configure(payload)
    assert "test-token" not in str(caught.value)
    assert notifier.settings_path.read_bytes() == before


@pytest.mark.parametrize("destination", [
    "https://evil.test/api/webhooks/123/test", "https://discord.com.evil.test/api/webhooks/123/test",
    "http://discord.com/api/webhooks/123/test", "https://discord.com@evil.test/api/webhooks/123/test",
    "https://discord.com/api/webhooks/123/test?redirect=evil", "https://discord.com/api/webhooks/123/test#secret",
    "https://discord.com:8443/api/webhooks/123/test", "https://discord.com/api/webhooks/123/../test",
])
def test_invalid_destination_is_rejected_and_never_connected(notifier, destination):
    with pytest.raises(ValueError):
        notifier.configure({"webhook_url": destination})
    notifier.env_path.write_text(f"DISCORD_WEBHOOK_URL={destination}", encoding="utf-8")
    assert not notifier.public_status()["configured"]
    assert notifier.deliver(CONFIG, RESULT) == "not_configured"


@pytest.mark.parametrize("host", ["discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com"])
def test_official_webhook_hosts_are_allowed(notifier, host):
    state = notifier.configure({"webhook_url": f"https://{host}/api/webhooks/123/test"})
    assert state["configured"]


def test_payload_has_target_seats_unpaid_boundary_and_only_existing_user_mention(notifier, monkeypatch):
    calls = capture_delivery(monkeypatch)
    result = {**RESULT, "message": "SECRET_SESSION_DATA"}
    assert notifier.deliver(CONFIG, result) == "sent"
    assert len(calls) == 1
    _, payload = calls[0]
    assert payload["content"] == "<@456>"
    assert payload["allowed_mentions"] == {"parse": [], "users": ["456"]}
    text = str(payload)
    for value in ("測試電影", "2026-09-28", "18:30", "G12", "G13", "活動票", "張數：2", "尚未付款", "確認送出或頁面轉址均不代表購票成功", TARGET):
        assert value in text
    assert "SECRET_SESSION_DATA" not in text
    assert "test-token" not in text


@pytest.mark.parametrize("mention", ["", "@everyone", "456,789", "<@456>", "１２３", "123456789012345678901"])
def test_invalid_or_absent_existing_mention_cannot_be_opted_in(notifier, monkeypatch, mention):
    notifier.env_path.write_text(f"DISCORD_WEBHOOK_URL={WEBHOOK}\nDISCORD_MENTION_USER_ID={mention}\n", encoding="utf-8")
    notifier.configure({"mention_enabled": True})
    calls = capture_delivery(monkeypatch)
    assert not notifier.public_status()["mention_enabled"]
    assert notifier.deliver(CONFIG, RESULT) == "sent"
    payload = calls[-1][1]
    assert payload["allowed_mentions"] == {"parse": []}
    assert "content" not in payload


def test_shared_mention_opt_out_can_be_overridden_only_for_existing_id(notifier, monkeypatch):
    notifier.env_path.write_text(f"DISCORD_WEBHOOK_URL={WEBHOOK}\nDISCORD_MENTION_USER_ID=456\nDISCORD_MENTION_ENABLED=false", encoding="utf-8")
    assert not notifier.public_status()["mention_enabled"]
    notifier.configure({"mention_enabled": True})
    calls = capture_delivery(monkeypatch)
    assert notifier.deliver(CONFIG, RESULT) == "sent"
    assert calls[-1][1]["allowed_mentions"] == {"parse": [], "users": ["456"]}


@pytest.mark.parametrize("target", ["https://evil.example/private?token=secret", "https://www.miramarcinemas.tw/Home/Index", TARGET + "&token=secret", None])
def test_invalid_target_is_omitted_from_notification(notifier, monkeypatch, target):
    calls = capture_delivery(monkeypatch)
    assert notifier.deliver({**CONFIG, "target_url": target}, RESULT) == "sent"
    assert "secret" not in str(calls[-1][1])
    assert "[場次資料]" not in str(calls[-1][1])


@pytest.mark.parametrize("status", sorted(notifications.TERMINAL))
def test_supported_notifications_always_say_unpaid(notifier, monkeypatch, status):
    calls = capture_delivery(monkeypatch)
    assert notifier.deliver(CONFIG, {"status": status}) == "sent"
    assert "尚未付款" in str(calls[-1][1])
    assert "未確認，請查看原瀏覽器" in str(calls[-1][1])


@pytest.mark.parametrize("status", ["awaiting_confirmation", "submitting_confirmation", "payment_redirect", "running", "waiting_seats", "waiting_sale", "stopped", "success", "unknown"])
def test_other_statuses_do_not_send(notifier, status):
    assert notifier.deliver(CONFIG, {"status": status}) == "disabled"


def test_unverified_payment_alert_does_not_claim_verified_payment_or_leak_payment_url(notifier, monkeypatch):
    calls = capture_delivery(monkeypatch)
    result = {"status": "needs_attention", "details": {
        "movie": "測試電影", "seats": ["G19"],
        "payment_url": "https://www.miramarcinemas.tw/Booking/Complete?token=SECRET_PAYMENT",
    }}
    assert notifier.deliver(CONFIG, result) == "sent"
    payload = str(calls[-1][1])
    assert "需要人工處理" in payload
    assert "付款畫面已核對" not in payload
    assert "SECRET_PAYMENT" not in payload
    assert "/Booking/Complete" not in payload
    assert "尚未付款" in payload


def test_verified_payment_notification_includes_amount_without_order_or_payment_url(notifier, monkeypatch):
    calls = capture_delivery(monkeypatch)
    result = {"status": "awaiting_payment", "details": {
        "movie": "(IMAX)惡靈古堡：爆發夜", "date": "2026-09-28", "time": "13:40", "seats": ["G19"],
        "amount": 580, "cinema": "美麗華影城", "auditorium": "銀幕位置(第IMAX廳)", "format": "IMAX",
        "order_id": "PRIVATE_ORDER_SENTINEL",
        "payment_url": "https://payment.ecpay.com.tw/Cashier/AioCheckOut/V5?token=PRIVATE_PAYMENT_SENTINEL",
    }}
    assert notifier.deliver(CONFIG, result) == "sent"
    payload = str(calls[-1][1])
    assert "付款畫面已核對" in payload
    assert "金額：NT$580" in payload
    assert "影城：美麗華影城｜影廳：銀幕位置(第IMAX廳)" in payload
    assert "版本：IMAX" in payload
    assert "G19" in payload
    assert "尚未付款" in payload
    assert "PRIVATE_ORDER_SENTINEL" not in payload
    assert "PRIVATE_PAYMENT_SENTINEL" not in payload
    assert "payment.ecpay.com.tw" not in payload


def test_test_message_is_explicitly_not_booking(notifier, monkeypatch):
    calls = capture_delivery(monkeypatch)
    assert notifier.deliver({}, {}, test=True) == "sent"
    assert "Discord 測試通知" in str(calls[-1][1])
    assert "沒有執行訂票" in str(calls[-1][1])
    assert "尚未付款" in str(calls[-1][1])


@pytest.mark.parametrize("code", [200, 204, 302, 429, 500])
def test_no_redirects_or_retry_and_only_success_codes_count(notifier, monkeypatch, code):
    calls = capture_delivery(monkeypatch, code)
    assert notifier.deliver(CONFIG, RESULT) == ("sent" if code in {200, 204} else "failed")
    assert len(calls) == 1


def test_transport_errors_never_escape_or_log_secret(notifier, monkeypatch, caplog):
    calls = []
    def fail(**kwargs):
        calls.append(kwargs)
        raise RuntimeError(f"transport failed {WEBHOOK}")
    monkeypatch.setattr(notifications.httpx, "Client", fail)
    assert notifier.deliver(CONFIG, RESULT) == "failed"
    assert len(calls) == 1
    assert "test-token" not in caplog.text


def test_httpx_request_logging_redacts_webhook_token(notifier, caplog):
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info('HTTP Request: POST %s "HTTP/1.1 204"', WEBHOOK)
    assert "test-token" not in caplog.text
    assert "redacted-discord-webhook" in caplog.text


def test_corrupt_settings_fail_closed_and_do_not_disclose_values(notifier):
    notifier.settings_path.write_text('{"enabled":true,"webhook_url":"SECRET', encoding="utf-8")
    assert notifier.public_status() == {"configured": False, "enabled": False, "mention_enabled": False, "source": "設定讀取失敗"}
    assert notifier.deliver(CONFIG, RESULT) == "failed"
    with pytest.raises(ValueError) as caught:
        notifier.configure({"enabled": False})
    assert "SECRET" not in str(caught.value)


def test_missing_env_has_no_destination_and_disabled_test_does_not_connect(notifier):
    notifier.env_path.unlink()
    assert not notifier.public_status()["configured"]
    assert notifier.deliver({}, {}, test=True) == "not_configured"
    notifier.configure({"enabled": False})
    assert notifier.deliver({}, {}, test=True) == "disabled"


def test_live_shared_enabled_changes_are_inherited_until_local_override(notifier):
    with notifier.env_path.open("a", encoding="utf-8") as output:
        output.write("DISCORD_ENABLED=false\n")
    assert not notifier.public_status()["enabled"]
    assert notifier.deliver(CONFIG, RESULT) == "disabled"
    notifier.configure({"enabled": True})
    assert notifier.public_status()["enabled"]
