import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tjoy_bot.app import TOKEN, create_app
from tjoy_bot.app import Service
from tjoy_bot.core import HOME, Job, Runner


class DummyService:
    def __init__(self):
        self.commands = []

    def action(self, action, payload):
        self.commands.append((action, payload))
        return {'running': False, 'jobs': []}

    def call(self, value, timeout=90):
        return value


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.service = DummyService()
        self.client = create_app(self.service).test_client()

    def test_dashboard_renders_without_starting_browser(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('9/15（二）23:00', response.get_data(as_text=True))
        self.assertEqual(self.service.commands, [])


    def test_mutation_requires_control_token(self):
        self.assertEqual(self.client.post('/api/start', json={}).status_code, 403)
        self.assertEqual(self.service.commands, [])
        self.assertEqual(self.client.post('/api/start', json={}, headers={'X-Tjoy-Token': TOKEN}).status_code, 200)
        self.assertEqual(self.service.commands, [('start', {})])

    def test_dns_rebinding_host_rejected(self):
        response = self.client.post('/api/start', json={}, headers={'Host': 'attacker.example', 'X-Tjoy-Token': TOKEN})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.service.commands, [])


class ReopenTests(unittest.IsolatedAsyncioTestCase):
    def page(self, closed=False):
        return SimpleNamespace(url=HOME, is_closed=Mock(return_value=closed),
                               bring_to_front=AsyncMock(), set_default_timeout=Mock())

    def service(self, pages):
        service = Service.__new__(Service)
        service.runner = Runner()
        service.runner.jobs = [Job(i+1, p) for i, p in enumerate(pages)]
        service.pw = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=AsyncMock()))
        service.browsers, service.events, service.processes = [], [], []
        service.preparing = False
        return service

    async def test_closed_slots_reopen_without_touching_live_window(self):
        live = self.page()
        service = self.service([live, self.page(True), self.page(True)])
        fresh = [self.page(), self.page()]
        service.pw.chromium.connect_over_cdp.side_effect = [
            SimpleNamespace(contexts=[SimpleNamespace(pages=[p])]) for p in fresh]
        with patch('tjoy_bot.app.chrome_executable', return_value='chrome.exe'), \
             patch('tjoy_bot.app.port_open', side_effect=[False, True, False, True]), \
             patch('tjoy_bot.app.subprocess.Popen') as launch:
            result = await service.prepare(3)
        self.assertEqual(launch.call_count, 2)
        self.assertIs(service.runner.jobs[0].page, live)
        self.assertEqual([j['closed'] for j in result['jobs']], [False, False, False])
        self.assertEqual([j.number for j in service.runner.jobs], [1, 2, 3])
        live.bring_to_front.assert_awaited_once()
        await service.prepare(3)
        self.assertEqual(service.pw.chromium.connect_over_cdp.await_count, 2)

    async def test_claimed_closed_window_cannot_restart_or_lose_claim(self):
        service = self.service([self.page(True)])
        service.runner.winner = 1
        with patch('tjoy_bot.app.chrome_executable', return_value='chrome.exe'), \
             patch('tjoy_bot.app.subprocess.Popen') as launch:
            with self.assertRaisesRegex(ValueError, '選位紀錄'):
                await service.prepare(1)
        launch.assert_not_called()
        self.assertEqual(service.runner.winner, 1)

    async def test_cannot_start_when_all_windows_closed(self):
        service = self.service([self.page(True)])
        with self.assertRaisesRegex(ValueError, '請先開啟視窗'):
            await service.runner.start()

