from datetime import timedelta
import time

import pytest

from .kkday import KkdayMonitor, KkdayObservation, NOTICE, parse_results, seed_url
from .monitor import MonitorConfig, MonitorError
from .test_monitor import NOW, DAY

CONFIG = MonitorConfig(destination='雲林')
TEXT = f'共有 1 個搜尋結果 22:01 1時 15分 台北 23:16 雲林 THSR 1305 預訂 {NOTICE}'


def observation(verification='unverified'):
    rows = parse_results(TEXT, CONFIG)[1]
    rows[0]['verification'] = verification
    return KkdayObservation(rows, seed_url(DAY))


def test_parse_visible_route_and_reject_partial_or_wrong_route():
    count, rows = parse_results(TEXT, CONFIG)
    assert count == 1 and rows[0]['train_no'] == '1305'
    assert not rows[0]['available'] and rows[0]['verification'] == 'unverified'
    for text in [TEXT.replace(NOTICE, ''), TEXT.replace('雲林', '左營'), TEXT + ' THSR 0809']:
        with pytest.raises(MonitorError):
            parse_results(text, CONFIG)
    assert parse_results('共有 0 個搜尋結果', CONFIG) == (0, [])
    with pytest.raises(MonitorError):
        parse_results('載入中', CONFIG)


def test_alert_dedup_reappearance_and_expiration():
    clock = [NOW]
    m = KkdayMonitor(clock=lambda: clock[0])
    m._day = DAY
    m._config = CONFIG
    m._apply(observation('review'))
    m._apply(observation('review'))
    assert m.snapshot()['cycle_count'] == 2
    assert len(m.snapshot()['alerts']) == 1
    m._apply(KkdayObservation([], seed_url(DAY)))
    m._apply(observation('review'))
    assert len(m.snapshot()['alerts']) == 2
    clock[0] += timedelta(seconds=91)
    assert not m.snapshot()['rows'][0]['available']
    assert m.snapshot()['rows'][0]['stale']


def test_filters_stop_and_next_day_do_not_publish():
    m = KkdayMonitor(clock=lambda: NOW)
    m._day = DAY
    m._config = MonitorConfig(destination='雲林', train_numbers='0809')
    m._apply(observation())
    assert not m.snapshot()['rows']
    m._config = CONFIG
    m.stop()
    m._apply(observation())
    assert m.snapshot()['cycle_count'] == 1


def test_worker_repeats_without_request_and_stops_cleanly():
    class Client:
        closed = False
        def fetch(self, *_):
            return observation()
        def close(self):
            self.closed = True
    client = Client()
    m = KkdayMonitor(client_factory=lambda *_: client, clock=lambda: NOW)
    m.poll_seconds = .02
    m.start(CONFIG)
    try:
        deadline = time.monotonic() + 2
        while m.snapshot()['cycle_count'] < 3 and time.monotonic() < deadline:
            time.sleep(.01)
        assert m.snapshot()['cycle_count'] >= 3
        assert not m.snapshot()['alerts']
    finally:
        m.stop()
        m._thread.join(2)
    assert client.closed and not m.snapshot()['running']
    assert m.snapshot()['next_check'] is None


def test_list_and_explicit_sold_out_never_trigger_available_alert():
    m = KkdayMonitor(clock=lambda: NOW)
    m._day = DAY
    for verification in ['unverified', 'sold_out', 'sold_out', 'unverified']:
        m._apply(observation(verification))
        assert not m.snapshot()['alerts']
        assert not any(r['available'] for r in m.snapshot()['rows'])


def test_discord_retries_failed_delivery_and_deduplicates_success():
    class Notifier:
        calls = 0
        def snapshot(self):
            return {'configured': True}
        def send(self, *_):
            self.calls += 1
            return self.calls > 1
    notifier = Notifier()
    m = KkdayMonitor(clock=lambda: NOW, notifier=notifier)
    m._day = DAY
    m._apply(observation('sold_out'))
    assert notifier.calls == 0
    m._apply(observation('review'))
    m._apply(observation('review'))
    m._apply(observation('review'))
    assert notifier.calls == 2
    m._apply(observation('sold_out'))
    m._apply(observation('review'))
    assert notifier.calls == 3


@pytest.mark.parametrize('delayed', [False, True])
def test_sold_out_dialog_is_acknowledged_without_further_booking(delayed):
    from .kkday import KkdayClient
    class Node:
        def __init__(self, page, kind):
            self.page, self.kind = page, kind
        def filter(self, **_):
            return self
        def count(self):
            return 1
        def inner_text(self, **_):
            if self.kind == 'card':
                return 'THSR 1305 預訂'
            if self.page.clicked and delayed and not self.page.delayed_once:
                self.page.delayed_once = True
                self.page.url += '#_=_'
                return '載入中'
            return '已售罄，請重新選擇' if self.page.clicked else TEXT
        def get_by_role(self, role, name, **_):
            assert name == '預訂'
            return self
        def click(self):
            self.page.clicked = True
            self.page.actions.append(self.kind)
    class Page:
        clicked = False
        url = seed_url(DAY)
        def __init__(self):
            self.actions = []
            self.delayed_once = False
        def locator(self, selector):
            return Node(self, 'body' if selector == 'body' else 'card')
        def get_by_text(self, *_args, **_kwargs):
            return None
        def get_by_role(self, role, name, **_):
            assert name == '我知道了'
            return Node(self, 'acknowledge')
    c = KkdayClient()
    c._page = Page()
    c._url = c._page.url
    result = c._verify_row({'train_no': '1305'})
    assert result['verification'] == 'sold_out' and not result['available']
    assert c._page.actions == ['card', 'acknowledge']
