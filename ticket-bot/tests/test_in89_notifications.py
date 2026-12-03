import pytest

from in89_bot.notifications import DiscordNotifier
from in89_bot.web_app import Controller
from in89_bot import flow, notifications


@pytest.fixture
def notifier(tmp_path):
    path = tmp_path / '.env'
    path.write_text('DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/123/test-token\nDISCORD_MENTION_USER_ID=456\n', encoding='utf-8')
    return DiscordNotifier(path)


def test_status_never_exposes_webhook_or_id(notifier):
    status = notifier.public_status()
    assert status['configured'] and status['mention_enabled']
    assert 'test-token' not in str(status) and '456' not in str(status)


def test_message_mentions_only_configured_user_and_unpaid(notifier, monkeypatch):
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
    config = dict(movie='復聯', date='2026-09-27', time='13:40', count=2, auto_next=True)
    assert notifier.deliver(config, {'status':'handoff', 'seats':['H-11','H-12']}) == 'sent'
    assert len(calls) == 1
    payload = calls[0]
    assert payload['allowed_mentions'] == {'parse': [], 'users': ['456']}
    assert payload['content'] == '<@456>'
    assert '尚未付款' in payload['embeds'][0]['description']
    assert 'H-11、H-12' in payload['embeds'][0]['description']
    assert '2026-09-27 13:40' in payload['embeds'][0]['description']


@pytest.mark.parametrize('value,expected', [
    ('DISCORD_ENABLED=false\nDISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/123/test', 'disabled'),
    ('DISCORD_WEBHOOK_URL=https://evil.test/api/webhooks/123/test', 'not_configured'),
    ('DISCORD_WEBHOOK_URL=https://discord.com.evil.test/api/webhooks/123/test', 'not_configured'),
    ('', 'not_configured'),
])
def test_disabled_or_invalid_never_connects(notifier, monkeypatch, value, expected):
    notifier.env_path.write_text(value)
    monkeypatch.setattr(notifications.httpx, 'Client', lambda **kw: pytest.fail('must not connect'))
    assert notifier.deliver({}, {'status':'handoff'}) == expected


def test_failure_is_redacted_without_retry(notifier, monkeypatch):
    def fail(**kwargs):
        raise RuntimeError('secret test-token')
    monkeypatch.setattr(notifications.httpx, 'Client', fail)
    assert notifier.deliver({}, {'status':'error'}) == 'failed'


@pytest.mark.parametrize('status,expected', [('handoff',1),('needs_attention',1),('error',1),('timeout',1),('stopped',0)])
def test_worker_notifies_once_only_on_terminal(monkeypatch, notifier, status, expected):
    calls = []
    monkeypatch.setattr(notifier, 'deliver', lambda *args, **kwargs: calls.append(args) or 'sent')
    controller = Controller(notifier)
    def fake_run(config, stop, publish):
        publish({'status':'waiting'})
        publish({'status':'selecting'})
        publish({'status':status, 'seats':['H-11']})
        publish({'status':status, 'seats':['H-11']})
    monkeypatch.setattr(flow, 'run', fake_run)
    controller.running = True
    controller.worker()
    assert len(calls) == expected
    assert not controller.running
    assert controller.discord_delivery == ('sent' if expected else 'not_sent')


def test_test_notification_does_not_start_booking(notifier, monkeypatch):
    calls=[]
    monkeypatch.setattr(notifier, 'deliver', lambda *args, **kw: calls.append(kw) or 'sent')
    c = Controller(notifier)
    assert c.test_discord() == {'delivery':'sent'}
    assert calls == [{'test':True}]
    assert not c.running and not c.busy


def test_stop_during_delivery_preserves_handoff(notifier):
    c = Controller(notifier)
    c.running = True
    c.publish({'status':'handoff', 'seats':['H-11']})
    c.stop()
    assert c.stop_event.is_set()
    assert c.result['status'] == 'handoff'
