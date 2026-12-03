import pytest

from skcinemas_bot import flow, notifications
from skcinemas_bot.notifications import DiscordNotifier
from skcinemas_bot.web_app import Controller


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    monkeypatch.setattr(notifications.httpx, 'Client',
        lambda **kwargs: pytest.fail('Notification tests must never connect to Discord'))


@pytest.fixture
def notifier(tmp_path):
    path = tmp_path / '.env'
    path.write_text('DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/123/test-token\nDISCORD_MENTION_USER_ID=456\n', encoding='utf-8')
    return DiscordNotifier(path)


def test_public_status_redacts_destination(notifier):
    status = notifier.public_status()
    assert status['configured'] and status['mention_enabled']
    assert 'test-token' not in str(status) and '456' not in str(status)


def test_payload_contains_target_seats_and_unpaid_only_allowed_user_mention(notifier, monkeypatch):
    calls = []
    class Client:
        def __init__(self, **kwargs):
            assert kwargs['follow_redirects'] is False
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def post(self, url, json):
            calls.append(json)
            return type('Response', (), {'status_code': 204})()
    monkeypatch.setattr(notifications.httpx, 'Client', Client)
    config = dict(target=dict(movie='測試電影', cinema='台北', date='2026-09-27', time='18:30', screen='1廳', format='2D'), count=2)
    assert notifier.deliver(config, dict(status='awaiting_payment', seats=['1-20', '1-19'])) == 'sent'
    assert len(calls) == 1
    payload = calls[0]
    assert payload['allowed_mentions'] == {'parse': [], 'users': ['456']}
    assert payload['content'] == '<@456>'
    text = str(payload)
    for expected in ['測試電影', '台北', '2026-09-27', '18:30', '1-20', '1-19', '尚未付款']:
        assert expected in text
    assert 'test-token' not in text


@pytest.mark.parametrize('value,expected', [
    ('DISCORD_ENABLED=false\nDISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/123/test', 'disabled'),
    ('DISCORD_WEBHOOK_URL=https://evil.test/api/webhooks/123/test', 'not_configured'),
    ('DISCORD_WEBHOOK_URL=https://discord.com.evil.test/api/webhooks/123/test', 'not_configured'),
    ('', 'not_configured'),
])
def test_invalid_or_disabled_never_connects(notifier, value, expected):
    notifier.env_path.write_text(value, encoding='utf-8')
    assert notifier.deliver({}, {'status': 'handoff'}) == expected


def test_failure_redacted_without_retry(notifier, monkeypatch):
    calls = []
    def fail(**kwargs):
        calls.append(kwargs)
        raise RuntimeError('secret test-token')
    monkeypatch.setattr(notifications.httpx, 'Client', fail)
    assert notifier.deliver({}, {'status': 'error'}) == 'failed'
    assert len(calls) == 1


@pytest.mark.parametrize('status', ['awaiting_payment', 'handoff', 'needs_attention', 'login_required', 'error', 'timeout', 'waiting', 'stopped'])
def test_worker_notifies_once_only_terminal(notifier, monkeypatch, status):
    calls = []
    monkeypatch.setattr(notifier, 'deliver', lambda *args, **kwargs: calls.append(args) or 'sent')
    controller = Controller(notifier)
    def fake_run(config, stop, publish):
        publish({'status': 'waiting'})
        publish({'status': status, 'seats': ['1-20']})
        publish({'status': status, 'seats': ['1-20']})
    monkeypatch.setattr(flow, 'run', fake_run)
    controller.running = True
    controller.worker()
    expected = status not in {'waiting', 'stopped'}
    assert len(calls) == int(expected)
    assert not controller.running
    assert controller.discord_delivery == ('sent' if expected else 'not_sent')
    assert controller.result['status'] == status


def test_delivery_failure_does_not_change_booking_result(notifier, monkeypatch):
    monkeypatch.setattr(notifier, 'deliver', lambda *args, **kwargs: 'failed')
    monkeypatch.setattr(flow, 'run', lambda config, stop, publish: dict(status='awaiting_payment', seats=['1-20']))
    controller = Controller(notifier)
    controller.worker()
    assert controller.result['status'] == 'awaiting_payment'
    assert controller.discord_delivery == 'failed'


def test_test_notification_does_not_start_booking(notifier, monkeypatch):
    calls = []
    monkeypatch.setattr(notifier, 'deliver', lambda *args, **kwargs: calls.append(kwargs) or 'sent')
    controller = Controller(notifier)
    assert controller.test_discord() == {'delivery': 'sent'}
    assert calls == [{'test': True}]
    assert not controller.running and not controller.busy


def test_stop_during_delivery_preserves_terminal_result(notifier, monkeypatch):
    controller = Controller(notifier)
    def deliver(*args, **kwargs):
        controller.stop()
        return 'sent'
    monkeypatch.setattr(notifier, 'deliver', deliver)
    monkeypatch.setattr(flow, 'run', lambda config, stop, publish: dict(status='awaiting_payment', seats=['1-20']))
    controller.running = True
    controller.worker()
    assert controller.stop_event.is_set()
    assert controller.result['status'] == 'awaiting_payment'
    assert controller.discord_delivery == 'sent'


def test_snapshot_reports_delivery_without_secrets(notifier):
    snapshot = Controller(notifier).snapshot()
    assert snapshot['discord']['configured']
    assert 'not_sent' in str(snapshot)
    assert 'test-token' not in str(snapshot) and '456' not in str(snapshot)
