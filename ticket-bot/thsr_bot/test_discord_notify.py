import json
import threading

import httpx
import pytest

from .discord_notify import DiscordNotifier
from .monitor import MonitorConfig

WEBHOOK = 'https://discord.com/api/webhooks/123456/token_for_local_test_only'
ENV = {'DISCORD_WEBHOOK_URL': WEBHOOK, 'DISCORD_MENTION_USER_ID': '123456789012345678'}
ROW = {'verification': 'available', 'train_no': '0813', 'departure': '22:01'}
CONFIG = MonitorConfig(destination='雲林')
SOURCE = 'https://www.kkday.com/zh-tw/transportation/list_page/taiwan/taipei-to-yunlin'
DAY = '2026-09-25'


def make(handler, env=None, **kwargs):
    return DiscordNotifier(env=ENV if env is None else env,
                           transport=httpx.MockTransport(handler), **kwargs)


def test_verified_payload_mentions_and_safe_snapshot():
    requests = []
    notifier = make(lambda request: requests.append(request) or httpx.Response(204))
    assert notifier.send(ROW, CONFIG, SOURCE, DAY)
    payload = json.loads(requests[0].content)
    assert payload['username'] == '高鐵監控'
    assert payload['allowed_mentions'] == {'parse': [], 'users': [ENV['DISCORD_MENTION_USER_ID']]}
    assert payload['embeds'][0]['title'] == 'KKday 高鐵餘位通知'
    assert '0813' in payload['embeds'][0]['description']
    assert '未保留座位' in payload['embeds'][0]['description']
    assert payload['embeds'][0]['fields'][0]['value'] == DAY
    status = notifier.snapshot()
    assert status['configured'] and status['last_sent'] and status['error'] is None
    assert WEBHOOK not in json.dumps(status)
    notifier.close()


@pytest.mark.parametrize('state', ['sold_out', 'unverified', 'unknown', '', None])
def test_unconfirmed_or_sold_out_never_sent(state):
    requests = []
    notifier = make(lambda request: requests.append(request) or httpx.Response(204))
    assert not notifier.send({**ROW, 'verification': state}, CONFIG, SOURCE, DAY)
    assert not requests
    notifier.close()


def test_review_is_an_explicit_uncertain_notice_and_stale_is_blocked():
    payloads = []
    notifier = make(lambda request: payloads.append(json.loads(request.content)) or httpx.Response(204))
    assert notifier.send({**ROW, 'verification': 'review'}, CONFIG, SOURCE, DAY)
    embed = payloads[0]['embeds'][0]
    assert embed['title'] == 'KKday 庫存查核需要確認'
    assert '尚未確認有位' in embed['description']
    assert '已確認可選班次' not in embed['description']
    assert not notifier.send({**ROW, 'stale': True}, CONFIG, SOURCE, DAY)
    assert len(payloads) == 1
    notifier.close()


def test_connection_test_cannot_claim_availability_and_no_mentions_by_default():
    payloads = []
    notifier = make(lambda request: payloads.append(json.loads(request.content)) or httpx.Response(200),
                    env={'DISCORD_WEBHOOK_URL': WEBHOOK})
    assert notifier.send({}, CONFIG, SOURCE, DAY, test=True)
    assert 'TEST' in payloads[0]['embeds'][0]['title']
    assert 'NOT AVAILABLE' in payloads[0]['embeds'][0]['description']
    assert payloads[0]['allowed_mentions'] == {'parse': [], 'users': []}
    notifier.close()


@pytest.mark.parametrize('url', [
    'http://discord.com/api/webhooks/123/token',
    'https://evil.example/api/webhooks/123/token',
    'https://discord.com.evil.example/api/webhooks/123/token',
    'https://discord.com@evil.example/api/webhooks/123/token',
    WEBHOOK + '?redirect=secret', WEBHOOK + '#fragment',
    'https://discord.com:443/api/webhooks/123/token',
])
def test_rejects_unapproved_webhook_urls_without_network_or_secret_output(url):
    requests = []
    notifier = make(lambda request: requests.append(request) or httpx.Response(204),
                    env={'DISCORD_WEBHOOK_URL': url})
    assert not notifier.configured
    assert not notifier.send(ROW, CONFIG, SOURCE, DAY)
    assert not requests and url not in json.dumps(notifier.snapshot())
    notifier.close()


def test_invalid_mention_and_missing_configuration_do_not_send():
    for env in ({}, {**ENV, 'DISCORD_MENTION_USER_ID': '@everyone'}):
        requests = []
        notifier = make(lambda request: requests.append(request) or httpx.Response(204), env=env)
        assert not notifier.configured
        assert not notifier.send(ROW, CONFIG, SOURCE, DAY)
        assert not requests
        notifier.close()


def test_redirects_are_not_followed_and_error_bodies_are_not_exposed():
    requests = []
    notifier = make(lambda request: requests.append(request) or httpx.Response(
        302, headers={'Location': 'https://evil.example/'}, text=WEBHOOK))
    assert not notifier.send(ROW, CONFIG, SOURCE, DAY)
    assert len(requests) == 1
    assert WEBHOOK not in json.dumps(notifier.snapshot())
    notifier.close()


def test_transport_error_never_exposes_request_or_secret():
    def fail(request):
        raise httpx.ConnectError(WEBHOOK, request=request)
    notifier = make(fail)
    assert not notifier.send(ROW, CONFIG, SOURCE, DAY)
    assert WEBHOOK not in json.dumps(notifier.snapshot())
    notifier.close()


@pytest.mark.parametrize(('retry_after', 'expected'), [(2.5, 3), (999999, 3600),
                                                        (-1, 60), ('nan', 60), (True, 60)])
def test_rate_limit_delays_retries_and_recovers(retry_after, expected):
    clock = [100.0]
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(429, json={'retry_after': retry_after}) if len(requests) == 1 else httpx.Response(204)
    notifier = make(handler, monotonic=lambda: clock[0])
    assert not notifier.send(ROW, CONFIG, SOURCE, DAY)
    assert notifier.snapshot()['retry_after_seconds'] == expected
    assert not notifier.send(ROW, CONFIG, SOURCE, DAY)
    assert len(requests) == 1
    clock[0] += expected
    assert notifier.send(ROW, CONFIG, SOURCE, DAY)
    assert notifier.snapshot()['error'] is None
    notifier.close()


@pytest.mark.parametrize('source', ['http://www.kkday.com/', 'https://evil.example/',
                                    'https://www.kkday.com@evil.example/'])
def test_invalid_notification_source_does_not_send(source):
    requests = []
    notifier = make(lambda request: requests.append(request) or httpx.Response(204))
    assert not notifier.send(ROW, CONFIG, source, DAY)
    assert not requests
    notifier.close()


def test_legacy_official_discord_host_is_supported():
    notifier = make(lambda request: httpx.Response(204),
                    env={'DISCORD_WEBHOOK_URL': WEBHOOK.replace('discord.com', 'discordapp.com')})
    assert notifier.send(ROW, CONFIG, SOURCE, DAY)
    notifier.close()


def test_snapshot_does_not_wait_for_network():
    entered, release, inspected = threading.Event(), threading.Event(), threading.Event()
    def handler(request):
        entered.set()
        assert release.wait(3)
        return httpx.Response(204)
    notifier = make(handler)
    sender = threading.Thread(target=lambda: notifier.send(ROW, CONFIG, SOURCE, DAY))
    sender.start()
    assert entered.wait(1)
    inspector = threading.Thread(target=lambda: (notifier.snapshot(), inspected.set()))
    inspector.start()
    try:
        assert inspected.wait(1), 'status must remain available while Discord is slow'
    finally:
        release.set()
        sender.join(3)
        inspector.join(3)
        notifier.close()
