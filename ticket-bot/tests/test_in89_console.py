from __future__ import annotations

import threading
import time

import pytest

from in89_bot import browser, flow, web_app

BASE = 'http://127.0.0.1:5091'


@pytest.fixture
def console(monkeypatch):
    monkeypatch.setattr(web_app.DiscordNotifier, 'deliver', lambda *args, **kwargs: 'sent')
    app = web_app.create_app()
    app.config['TESTING'] = True
    return app, app.test_client()


def post(console, path, payload=None, **overrides):
    app, client = console
    headers = {'Origin': BASE, 'X-CSRF-Token': app.csrf_token}
    headers.update(overrides)
    return client.post(path, base_url=BASE, json={} if payload is None else payload, headers=headers)


def test_home_and_identity(console):
    app, client = console
    response = client.get('/', base_url=BASE)
    assert response.status_code == 200
    assert app.csrf_token.encode() in response.data
    assert client.get('/api/status', base_url=BASE).json['service'] == web_app.SERVICE
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['X-Frame-Options'] == 'DENY'


@pytest.mark.parametrize('headers', [
    {}, {'Origin': BASE}, {'Origin': 'https://evil.example'},
    {'Origin': BASE, 'X-CSRF-Token': 'wrong'},
])
def test_write_auth_rejected(console, headers):
    _, client = console
    assert client.post('/api/stop', base_url=BASE, json={}, headers=headers).status_code == 403


def test_host_and_fetch_origin_rejected(console):
    _, client = console
    assert client.get('/api/status', base_url='http://evil.example:5091').status_code == 403
    assert post(console, '/api/stop', **{'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert post(console, '/api/stop').status_code == 200


def test_json_content_and_limit(console):
    app, client = console
    headers = {'Origin': BASE, 'X-CSRF-Token': app.csrf_token}
    assert client.post('/api/start', base_url=BASE, data='{}', headers=headers).status_code == 415
    assert post(console, '/api/start', {'movie': 'x' * 17000}).status_code == 413
    assert client.post('/api/start', base_url=BASE, data='{', content_type='application/json', headers=headers).status_code == 400


@pytest.mark.parametrize('payload', [
    [], 'movie', {'unknown': 1}, {'count': True}, {'count': 0}, {'count': 5},
    {'count': 1.5}, {'count': '1'}, {'interval': 2}, {'timeout': 7201},
    {'date': '2026-02-30'}, {'time': '25:00'}, {'movie': ''},
    {'movie': None}, {'auto_next': 'false'}, {'preferred_row': []},
])
def test_invalid_config(payload):
    with pytest.raises(ValueError):
        web_app.validate_config(payload)


def test_defaults_and_custom_valid_config():
    assert web_app.validate_config({}) == web_app.DEFAULT_CONFIG
    config = web_app.validate_config({'count': 4, 'preferred_row': ' H ', 'auto_next': True})
    assert config['preferred_row'] == 'H'
    assert config['count'] == 4
    assert config['auto_next'] is True


def test_invalid_api_does_not_touch_browser(console, monkeypatch):
    def unexpected():
        pytest.fail('invalid config must not connect browser')
    monkeypatch.setattr(browser, 'verify_browser', unexpected)
    assert post(console, '/api/start', {'count': 0}).status_code == 400


def test_browser_and_inspect_endpoints(console, monkeypatch):
    calls = []
    monkeypatch.setattr(browser, 'verify_browser', lambda: calls.append('verify'))
    monkeypatch.setattr(browser, 'launch_browser', lambda: 'opened')
    monkeypatch.setattr(flow, 'inspect_page', lambda: {'available': 7})
    assert post(console, '/api/browser').json == {'message': 'opened'}
    assert post(console, '/api/inspect').json == {'available': 7}
    assert calls == ['verify']


def test_exclusive_blocks_start_and_other_inspection(console, monkeypatch):
    app, _ = console
    started, release = threading.Event(), threading.Event()
    def inspect():
        started.set()
        assert release.wait(3)
        return {}
    monkeypatch.setattr(browser, 'verify_browser', lambda: None)
    monkeypatch.setattr(flow, 'inspect_page', inspect)
    thread = threading.Thread(target=app.controller.inspect)
    thread.start()
    try:
        assert started.wait(2)
        assert app.controller.snapshot()['busy']
        assert post(console, '/api/start').status_code == 409
        assert post(console, '/api/browser').status_code == 409
        assert post(console, '/api/inspect').status_code == 409
    finally:
        release.set()
        thread.join(3)
    assert not app.controller.snapshot()['busy']


def wait_idle(controller):
    deadline = time.monotonic() + 3
    while controller.snapshot()['running'] and time.monotonic() < deadline:
        time.sleep(.01)
    assert not controller.snapshot()['running']


def test_worker_stop_and_duplicate_start(console, monkeypatch):
    app, _ = console
    started = threading.Event()
    def run(config, stop, publish):
        started.set()
        assert config == web_app.DEFAULT_CONFIG
        assert stop.wait(3)
        publish({'status': 'stopped', 'message': 'stopped safely'})
    monkeypatch.setattr(browser, 'verify_browser', lambda: None)
    monkeypatch.setattr(flow, 'run', run)
    assert post(console, '/api/start').status_code == 200
    try:
        assert started.wait(2)
        assert post(console, '/api/start').status_code == 409
        assert post(console, '/api/inspect').status_code == 409
        assert post(console, '/api/browser').status_code == 409
    finally:
        assert post(console, '/api/stop').status_code == 200
        wait_idle(app.controller)
    assert app.controller.snapshot()['status'] == 'stopped'


def test_worker_exception_releases_and_redacts(console, monkeypatch):
    app, _ = console
    def run(*args):
        raise RuntimeError('PRIVATE_COOKIE_SECRET')
    monkeypatch.setattr(browser, 'verify_browser', lambda: None)
    monkeypatch.setattr(flow, 'run', run)
    assert post(console, '/api/start').status_code == 200
    wait_idle(app.controller)
    state = app.controller.snapshot()
    assert state['status'] == 'error'
    assert 'PRIVATE_COOKIE_SECRET' not in str(state)


def test_exclusive_exception_clears_busy(console):
    app, _ = console
    def fail():
        raise ValueError('failed')
    with pytest.raises(ValueError):
        app.controller.exclusive(fail)
    assert not app.controller.snapshot()['busy']
