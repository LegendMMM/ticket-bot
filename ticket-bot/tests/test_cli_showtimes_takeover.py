from __future__ import annotations

from click.testing import CliRunner

from ticket_bot.cli import cli
from ticket_bot.config import AppConfig, EventConfig, SessionConfig


def test_showtimes_takeover_command_applies_settings(monkeypatch):
    captured = {}

    class DummyBot:
        def __init__(self, cfg, event, session=None):
            captured["cfg"] = cfg
            captured["event"] = event
            captured["session"] = session

        async def run(self):
            return True

        async def close(self):
            return None

    cfg = AppConfig(
        events=[
            EventConfig(
                name="ShowTimes Demo",
                platform="showtimes",
                url="https://www.showtimes.com.tw/ticketing",
                ticket_count=2,
            )
        ],
        sessions=[SessionConfig(name="demo", user_data_dir="./profile")],
    )

    monkeypatch.setattr("ticket_bot.cli.load_config", lambda _path: cfg)
    monkeypatch.setattr("ticket_bot.platforms.showtimes.ShowtimesBot", DummyBot)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "--config",
            "config.yaml",
            "showtimes-takeover",
            "--debug-port",
            "9555",
            "--page-url-substring",
            "showtimes.com.tw/ticketing/cart",
            "--count",
            "3",
            "--ticket-type",
            "student",
            "--showtime",
            "19:00",
            "--manual-seat-selection",
            "--skip-concessions",
        ],
    )

    assert result.exit_code == 0
    assert "order submitted and payment page reached" in result.output.lower()
    assert "complete payment manually" in result.output.lower()
    assert captured["cfg"].showtimes.takeover.enabled is True
    assert captured["cfg"].showtimes.takeover.debug_port == 9555
    assert captured["cfg"].showtimes.takeover.page_url_substring == "showtimes.com.tw/ticketing/cart"
    assert captured["cfg"].showtimes.attach_cdp_url == "http://127.0.0.1:9555"
    assert captured["cfg"].browser.takeover_from_current_page is True
    assert captured["cfg"].showtimes.ticket_type == "student"
    assert captured["cfg"].showtimes.showtime_keyword == "19:00"
    assert captured["cfg"].showtimes.manual_seat_selection is True
    assert captured["cfg"].showtimes.skip_concessions is True
    assert captured["event"].ticket_count == 3
    assert captured["event"].date_keyword == "19:00"
    assert captured["session"].name == "demo"
