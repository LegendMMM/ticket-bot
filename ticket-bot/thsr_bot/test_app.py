"""Local API lifecycle and cross-site request protection checks."""
import json
import re

import pytest

from .app import ORIGIN, SERVICE, create_app
from .core import BookingConfig


class FakeRunner:
    def __init__(self):
        self.running = False
        self.resumed = False
        self.config = {}

    def snapshot(self):
        return {"phase": "searching" if self.running else "idle", "message": "ready", "running": self.running,
                "attempts": 0, "events": [], "config": self.config, "browser_open": self.running}

    def start(self, config):
        if self.running:
            raise RuntimeError("任務執行中")
        self.running = True
        self.config = config.as_dict()

    def stop(self):
        self.running = False

    def resume(self):
        if not self.running:
            raise RuntimeError("沒有執行中的任務")
        self.resumed = True


@pytest.fixture
def console(tmp_path):
    runner = FakeRunner()
    path = tmp_path / "settings.json"
    app = create_app(runner=runner, settings_path=path)
    app.config.update(TESTING=True)
    client = app.test_client()
    page = client.get("/", base_url=ORIGIN)
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": token}
    return client, runner, path, headers


def post(console, route, body=None, **kwargs):
    client, _, _, headers = console
    return client.post(route, json={} if body is None else body, base_url=ORIGIN, headers=headers, **kwargs)


def test_api_lifecycle_and_saved_settings(console):
    client, runner, path, _ = console
    defaults = BookingConfig.defaults().as_dict()
    response = post(console, "/api/start", defaults)
    assert response.status_code == 200
    assert response.json["running"] is True
    assert response.json["service"] == SERVICE
    assert json.loads(path.read_text(encoding="utf-8")) == runner.config
    assert post(console, "/api/start", defaults).status_code == 409
    assert post(console, "/api/resume").status_code == 200
    assert runner.resumed
    assert post(console, "/api/stop").json["running"] is False
    assert post(console, "/api/resume").status_code == 409
    assert client.get("/api/status", base_url=ORIGIN).json["running"] is False


@pytest.mark.parametrize("route", ["/api/start", "/api/stop", "/api/resume"])
def test_mutations_require_token_origin_and_json(console, route):
    client, runner, path, headers = console
    assert client.post(route, json={}, base_url=ORIGIN).status_code == 403
    assert client.post(route, json={}, base_url=ORIGIN, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post(route, json={}, base_url=ORIGIN, headers={**headers, "Origin": "https://evil.example"}).status_code == 403
    assert client.post(route, json={}, base_url=ORIGIN, headers={**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post(route, data="{}", base_url=ORIGIN, headers=headers).status_code == 415
    assert not runner.running
    assert not path.exists()


def test_host_rebinding_rejected(console):
    client, _, _, _ = console
    assert client.get("/api/status", base_url="http://evil.example:5090").status_code == 403
    assert client.get("/", base_url="http://localhost:5090").status_code == 403


def test_invalid_configuration_never_starts_or_saves(console):
    _, runner, path, _ = console
    config = BookingConfig.defaults().as_dict()
    config["destination"] = config["origin"]
    assert post(console, "/api/start", config).status_code == 400
    assert not runner.running
    assert not path.exists()
    assert post(console, "/api/start", []).status_code == 400


def test_malformed_and_oversized_json(console):
    client, _, _, headers = console
    assert client.post("/api/start", data="{", content_type="application/json", base_url=ORIGIN, headers=headers).status_code == 400
    assert client.post("/api/start", data="x" * 17000, content_type="application/json", base_url=ORIGIN, headers=headers).status_code == 413


def test_corrupt_settings_fall_back_and_headers_prevent_caching(console):
    client, _, path, _ = console
    path.write_text("{", encoding="utf-8")
    page = client.get("/", base_url=ORIGIN)
    assert page.status_code == 200
    assert "高鐵訂票助手" in page.text
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["X-Frame-Options"] == "DENY"


def test_pages_receive_distinct_tokens(console):
    client, _, _, headers = console
    page = client.get("/", base_url=ORIGIN)
    assert headers["X-CSRF-Token"] not in page.text
    assert post(console, "/api/stop").status_code == 200
