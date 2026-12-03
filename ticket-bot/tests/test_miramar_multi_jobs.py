from __future__ import annotations

import threading

from miramar_bot import web_app

BASE = 'http://127.0.0.1:5080'
TARGET = 'https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203'


def post(app, path, payload):
    return app.test_client().post(path, base_url=BASE, json=payload,
                                 headers={'X-CSRF-Token':app.csrf_token})


def test_create_clone_restore_and_isolated_settings(tmp_path):
    app = web_app.create_app(tmp_path / 'config.json')
    app.controller.config.update(target_url=TARGET, sale_time='2030-01-01T12:00:00+08:00')
    result = post(app, '/api/jobs', {'name':'晚場', 'copy_from':'default'})
    assert result.status_code == 200
    item = result.get_json()
    job = app.job_manager.get(item['id'])
    assert job.config['target_url'] == TARGET
    assert job.config['sale_time'] == ''
    assert job.browser.CDP_PORT != app.controller.browser.CDP_PORT
    assert job.notifier.settings_path != app.controller.notifier.settings_path
    assert job.config is not app.controller.config
    restored = web_app.create_app(tmp_path / 'config.json')
    child = restored.job_manager.get(item['id'])
    assert child.config['target_url'] == TARGET
    assert not child.running
    assert child.browser.CDP_PORT == item['port']


def test_parallel_create_allocates_unique_ports(tmp_path):
    app = web_app.create_app(tmp_path / 'config.json')
    items = []
    threads = [threading.Thread(target=lambda: items.append(app.job_manager.create('任務'))) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({item['port'] for item in items}) == 6
    assert len({item['id'] for item in items}) == 6


def test_routing_stops_only_selected_job_and_requires_csrf(tmp_path):
    app = web_app.create_app(tmp_path / 'config.json')
    item = app.job_manager.create('第二場')
    child = app.job_manager.get(item['id'])
    stops = []
    class Flow:
        def request_stop(self):
            stops.append(True)
    child.running = True
    child.flow = Flow()
    assert post(app, '/api/stop?job='+item['id'], {}).status_code == 200
    assert stops == [True]
    assert app.controller.result['status'] == 'idle'
    response = app.test_client().post('/api/jobs', base_url=BASE, json={'name':'bad'})
    assert response.status_code == 403
    assert post(app, '/api/start?job=nonexistent', {}).status_code == 400
    assert post(app, '/api/jobs', {'name':'bad', 'port':9222}).status_code == 400


def test_claim_release_requires_idle_and_explicit_confirmation(tmp_path):
    app = web_app.create_app(tmp_path / 'config.json')
    assert post(app, '/api/jobs/release', {}).status_code == 400
    app.controller.running = True
    assert post(app, '/api/jobs/release', {'confirmed':True}).status_code == 409
    app.controller.running = False
    assert post(app, '/api/jobs/release', {'confirmed':True}).status_code == 200


def test_corrupt_registry_is_preserved_and_creation_disabled(tmp_path):
    root = tmp_path / 'miramar-jobs'
    root.mkdir()
    path = root / 'registry.json'
    path.write_text('{broken', encoding='utf-8')
    app = web_app.create_app(tmp_path / 'config.json')
    assert app.job_manager.error
    assert post(app, '/api/jobs', {'name':'new'}).status_code == 400
    assert path.read_text(encoding='utf-8') == '{broken'


def test_parallel_workers_receive_distinct_browser_and_notification_context(tmp_path, monkeypatch):
    import asyncio
    from miramar_bot import browser
    from ticket_bot.miramar_takeover.models import MiramarConfig
    release = threading.Event()
    seen = []
    delivered = []
    class Flow:
        def __init__(self, config, on_status, **kwargs):
            seen.append(kwargs)
        async def run(self):
            while not release.is_set():
                await asyncio.sleep(0.001)
            return {'status':'awaiting_payment', 'message':'verified', 'details':{}}
    monkeypatch.setattr(web_app, '_core', lambda: (MiramarConfig, Flow, None))
    monkeypatch.setattr(browser, 'verify_managed_browser', lambda *args, **kwargs: None)
    monkeypatch.setattr(web_app.DiscordNotifier, 'deliver', lambda self, config, result: delivered.append(config['job_name']) or 'sent')
    app = web_app.create_app(tmp_path / 'config.json')
    item = app.job_manager.create('第二場')
    child = app.job_manager.get(item['id'])
    try:
        assert post(app, '/api/start', {'target_url':TARGET}).status_code == 200
        assert post(app, '/api/start?job='+item['id'], {'target_url':TARGET}).status_code == 200
        assert len({entry['cdp_url'] for entry in seen}) == 2
        assert len({entry['job_id'] for entry in seen}) == 2
        assert seen[0]['coordinator'] is seen[1]['coordinator']
        assert app.controller.running and child.running
    finally:
        release.set()
        for job in (app.controller, child):
            if job.thread:
                job.thread.join(2)
            if job.notification_thread:
                job.notification_thread.join(2)
    assert sorted(delivered) == sorted(['預設任務','第二場'])


def test_discovery_clone_restores_search_criteria_without_starting(tmp_path):
    app = web_app.create_app(tmp_path / 'config.json')
    app.controller.config.update(target_mode='discover', target_url='', movie_name='測試特別場',
                                 show_date='2030-01-02', show_time='19:30', sale_time='2030-01-01T12:00:00+08:00')
    item = app.job_manager.create('搜尋副本', 'default')
    restored = web_app.create_app(tmp_path / 'config.json')
    job = restored.job_manager.get(item['id'])
    assert job.config['target_mode'] == 'discover'
    assert job.config['movie_name'] == '測試特別場'
    assert job.config['show_time'] == '19:30'
    assert job.config['target_url'] == ''
    assert not job.running


def test_rename_and_delete_persist_and_never_touch_default_or_busy_jobs(tmp_path):
    import json
    import pytest
    app = web_app.create_app(tmp_path / 'config.json')
    manager = app.job_manager
    first, second = manager.create('早場'), manager.create('晚場')
    assert manager.rename(first['id'], '  改名  ')['name'] == '改名'
    for bad in ('', ' ', 'x' * 61, None):
        with pytest.raises(ValueError):
            manager.rename(first['id'], bad)
    for refused in (lambda: manager.rename('default', '新名'), lambda: manager.delete('default'),
                    lambda: manager.delete('nonexistent')):
        with pytest.raises(ValueError):
            refused()

    child = manager.get(second['id'])
    child.running = True
    with pytest.raises(web_app.BusyError):
        manager.delete(second['id'])
    child.running = False
    show = {'movie_id': 'ee9dbefb-9630-43cb-9dd3-545306006663', 'session': '437203'}
    assert manager.coordinator.claim(second['id'], show, ['G12']) and manager.coordinator.claim(first['id'], show, ['G13'])
    manager.delete(second['id'])
    assert manager.coordinator.count_for_job(second['id']) == 0 and manager.coordinator.count_for_job(first['id']) == 1

    saved = json.loads((tmp_path / 'miramar-jobs' / 'registry.json').read_text(encoding='utf-8'))
    assert saved == {'version': 1, 'jobs': [{'id': first['id'], 'name': '改名', 'port': first['port']}]}
    restored = web_app.create_app(tmp_path / 'config.json').job_manager
    assert not restored.error and set(restored.jobs) == {'default', first['id']}
    assert restored.get(first['id']).job_name == '改名'


def test_rename_and_delete_are_refused_while_the_registry_is_unreadable(tmp_path):
    import pytest
    root = tmp_path / 'miramar-jobs'
    root.mkdir()
    (root / 'registry.json').write_text('{broken', encoding='utf-8')
    manager = web_app.create_app(tmp_path / 'config.json').job_manager
    for refused in (lambda: manager.rename('default', 'x'), lambda: manager.delete('default')):
        with pytest.raises(ValueError):
            refused()
    assert (root / 'registry.json').read_text(encoding='utf-8') == '{broken'
