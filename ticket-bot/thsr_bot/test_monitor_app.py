"""Monitor API wiring and credential boundary checks; no external requests."""
import re

import pytest

from .app import ORIGIN, SERVICE, create_app
from .monitor import MonitorConfig
from .test_app import FakeRunner


class FakeMonitor:
    def __init__(self):
        self.configured = False
        self.running = False
        self.credentials = None
        self.config = MonitorConfig.defaults().as_dict()
        self.calls = []

    def configure(self, client_id, client_secret):
        if self.running:
            raise RuntimeError("secret must not be echoed")
        self.credentials = (client_id, client_secret)
        self.configured = True
        self.calls.append("configure")

    def start(self, config):
        if not self.configured or self.running:
            raise RuntimeError("請先設定金鑰，且僅能執行一個監控")
        self.config = config.as_dict()
        self.running = True
        self.calls.append("start")

    def stop(self):
        self.running = False
        self.calls.append("stop")

    def snapshot(self):
        return {"configured": self.configured, "running": self.running,
                "phase": "monitoring" if self.running else "idle", "message": "監控測試",
                "config": self.config, "today": "2026-09-25", "poll_seconds": 600,
                "next_check": None, "last_checked": None, "source_updated": None,
                "rows": [], "events": [], "alerts": [], "error_count": 0}


@pytest.fixture
def monitor_console(tmp_path):
    monitor = FakeMonitor()
    path = tmp_path / "settings.json"
    app = create_app(runner=FakeRunner(), settings_path=path, monitor=monitor)
    app.config.update(TESTING=True)
    client = app.test_client()
    page = client.get("/", base_url=ORIGIN)
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)
    return client, monitor, path, {"Origin": ORIGIN, "X-CSRF-Token": token}


def post(console, route, body):
    client, _, _, headers = console
    return client.post(route, base_url=ORIGIN, headers=headers, json=body)


def test_home_is_monitor_and_booking_remains_separate(monitor_console):
    client, monitor, _, _ = monitor_console
    home = client.get("/", base_url=ORIGIN)
    assert "KKday" in home.text
    assert "30 秒" in home.text
    assert 'type="password"' not in home.text
    assert 'www.kkday.com' in home.text
    assert 'name="date"' not in home.text
    assert 'name="interval_seconds"' not in home.text
    assert 'href="/booking"' in home.text
    assert "高鐵訂票助手" in client.get("/booking", base_url=ORIGIN).text
    assert client.get("/api/status", base_url=ORIGIN).json["service"] == SERVICE
    snapshot = client.get("/api/monitor/status", base_url=ORIGIN).json
    assert not snapshot["configured"]
    assert snapshot["rows"] == []
    assert monitor.calls == []


def test_credential_and_monitor_lifecycle_without_disk_writes(monitor_console):
    client, monitor, path, _ = monitor_console
    config = MonitorConfig.defaults().as_dict()
    assert post(monitor_console, "/api/monitor/start", config).status_code == 409
    response = post(monitor_console, "/api/monitor/credentials", {"client_id": "test-id-unique", "client_secret": "test-secret-unique"})
    assert response.status_code == 200
    assert response.json["configured"]
    assert "test-id-unique" not in response.text
    assert "test-secret-unique" not in response.text
    assert monitor.credentials == ("test-id-unique", "test-secret-unique")
    assert monitor.calls == ["configure"]
    assert post(monitor_console, "/api/monitor/start", config).json["running"]
    assert post(monitor_console, "/api/monitor/start", config).status_code == 409
    response = post(monitor_console, "/api/monitor/credentials", {"client_id": "new-id", "client_secret": "new-secret"})
    assert response.status_code == 409
    assert "secret" not in response.text
    assert not post(monitor_console, "/api/monitor/stop", {}).json["running"]
    assert client.get("/api/monitor/status", base_url=ORIGIN).json["configured"]
    assert not path.exists()
    assert not list(path.parent.iterdir())


@pytest.mark.parametrize("route", ["credentials", "start", "stop"])
def test_all_monitor_mutations_require_same_origin_token_and_json(monitor_console, route):
    client, monitor, _, headers = monitor_console
    url = f"/api/monitor/{route}"
    for bad_headers in [{}, {"Origin": ORIGIN}, {**headers, "Origin": "https://evil.example"},
                        {**headers, "Sec-Fetch-Site": "cross-site"}, {**headers, "X-CSRF-Token": "invalid"}]:
        assert client.post(url, base_url=ORIGIN, headers=bad_headers, json={}).status_code == 403
    assert client.post(url, base_url=ORIGIN, headers=headers, data="{}").status_code == 415
    assert client.post(url, base_url="http://evil.example:5090", headers=headers, json={}).status_code == 403
    assert monitor.calls == []


@pytest.mark.parametrize("body", [[], {}, {"client_id": "x"}, {"client_id": 4, "client_secret": "x"},
                                 {"client_id": " ", "client_secret": "x"},
                                 {"client_id": "x", "client_secret": "x", "save": True}])
def test_invalid_credentials_never_reach_monitor(monitor_console, body):
    _, monitor, _, _ = monitor_console
    assert post(monitor_console, "/api/monitor/credentials", body).status_code == 400
    assert monitor.calls == []


def test_credentials_error_does_not_echo_or_log_values(monitor_console, monkeypatch, caplog):
    _, monitor, _, _ = monitor_console

    def broken(_id, secret):
        raise OSError(f"sensitive: {secret}")

    monkeypatch.setattr(monitor, "configure", broken)
    response = post(monitor_console, "/api/monitor/credentials", {"client_id": "id", "client_secret": "UNIQUE-SECRET"})
    assert response.status_code == 500
    assert "UNIQUE-SECRET" not in response.text
    assert "UNIQUE-SECRET" not in caplog.text


def test_monitor_config_rejects_date_poll_override_and_unknown_fields(monitor_console):
    _, monitor, _, _ = monitor_console
    for extra in [{"date": "2026-09-30"}, {"interval_seconds": 1}, {"client_secret": "not-a-setting"}]:
        body = {**MonitorConfig.defaults().as_dict(), **extra}
        assert post(monitor_console, "/api/monitor/start", body).status_code == 400
    assert post(monitor_console, "/api/monitor/stop", {"force": True}).status_code == 400
    assert monitor.calls == []


def test_credentials_malformed_or_oversized_body(monitor_console):
    client, _, _, headers = monitor_console
    for body, status in [("{", 400), ("x" * 17000, 413)]:
        response = client.post("/api/monitor/credentials", base_url=ORIGIN, headers=headers,
                               data=body, content_type="application/json")
        assert response.status_code == status
