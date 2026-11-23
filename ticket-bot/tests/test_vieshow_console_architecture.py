from __future__ import annotations

import asyncio

import pytest

from ticket_bot.config import AppConfig
from ticket_bot.web.app import create_app
from ticket_bot.web.notifications import NotificationService
from ticket_bot.web.runtime import build_runtime_objects


def test_settings_survive_restart_without_saving_secrets(tmp_path):
    path = str(tmp_path / "config.yaml")
    client = create_app(path).test_client()
    response = client.put("/api/settings", json={"settings": {
        "ticket_count": 3, "selected_showtime_value": "11:00",
        "ishow_password": "secret-password", "ishow_email": "private@example.com",
        "discord_webhook_url": "https://discord.com/api/webhooks/secret",
    }})
    assert response.status_code == 200
    saved = create_app(path).test_client().get("/api/settings").get_json()["settings"]
    assert saved == {"ticket_count": 3, "selected_showtime_value": "11:00"}
    assert "secret" not in (tmp_path / "vieshow.settings.local.json").read_text()


@pytest.mark.parametrize("endpoint", ["/api/start", "/api/settings", "/api/notifications/discord", "/api/takeover/showtimes"])
def test_non_object_payloads_return_400(tmp_path, endpoint):
    client = create_app(str(tmp_path / "config.yaml")).test_client()
    method = client.put if endpoint == "/api/settings" else client.post
    assert method(endpoint, json=["invalid"]).status_code == 400


@pytest.mark.parametrize("data", [
    {"ticket_count": -1}, {"watch_interval": "NaN"}, {"watch_interval": 0},
    {"takeover_config": {"debug_port": 70000}}, {"sale_time": "not-a-time"},
])
def test_invalid_run_configuration_is_rejected(data):
    with pytest.raises(ValueError):
        build_runtime_objects(data)


def test_runtime_isolated_and_explicit_immediate_mode_ignores_saved_date():
    base = AppConfig()
    run = build_runtime_objects({
        "mode": "takeover", "selected_showtime_option_id": "0", "selected_showtime_value": "11:00",
        "sale_time_enabled": False, "sale_time_date": "2030-01-01", "sale_time_time": "11:00",
    }, base)
    assert run.event.sale_time == ""
    assert run.event.presale_code == "0"
    assert run.config.vieshow.showtime_keyword == "11:00"
    assert base.vieshow.showtime_keyword == ""
    assert run.config is not base


def test_failed_notification_persistence_does_not_change_active_webhook(tmp_path):
    async def sender(**kwargs):
        return True

    def fail(*args):
        raise OSError("disk full")

    service = NotificationService(tmp_path / ".env", "https://discord.com/api/webhooks/old", sender, fail)
    with pytest.raises(OSError):
        asyncio.run(service.configure("https://discord.com/api/webhooks/new"))
    assert service.webhook.endswith("/old")


def test_console_serves_modular_assets_and_health(tmp_path):
    client = create_app(str(tmp_path / "config.yaml")).test_client()
    assert client.get("/api/health").get_json()["architecture"] == "vieshow-modular"
    page = client.get("/")
    assert page.status_code == 200
    for asset in ("console.js", "console.css"):
        assert asset.encode() in page.data
        assert client.get(f"/static/{asset}").status_code == 200


def test_console_never_uses_native_dialogs():
    """The Claude App browser pane answers confirm()/prompt() with 'cancel' instantly."""
    import re
    from pathlib import Path

    import ticket_bot.web as web_package

    source = (Path(web_package.__file__).parent / "static" / "console.js").read_text(encoding="utf-8")
    code = "\n".join(line.split("//", 1)[0] for line in source.splitlines())
    assert not re.search(r"(?<![\w.$])(confirm|prompt|alert)\s*\(", code)
    assert not re.search(r"window\.(confirm|prompt|alert)\s*\(", code)
