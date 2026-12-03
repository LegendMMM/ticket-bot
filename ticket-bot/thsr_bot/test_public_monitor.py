from datetime import timedelta
from types import SimpleNamespace

from .monitor import MonitorConfig
from .public_monitor import PublicSeatMonitor
from .test_monitor import DAY, NOW, wait_phase


def result():
    return SimpleNamespace(source_url='https://www.opendata.vip/tdx/thsrSeatStatus?station=1000',
        rows=[dict(train_no='1337', departure='22:21', arrival='—', standard='O', business='X',
                   source_updated=None, stale=False, available=False, reported_available=True,
                   status='網站停靠站顯示：尚有餘位（整段餘位未確認）')])


def test_no_credentials_and_no_network_on_creation():
    monitor = PublicSeatMonitor(client_factory=lambda *_: None, clock=lambda: NOW)
    state = monitor.snapshot()
    assert state['configured'] and not state['running']
    assert not state['source_date_verified']
    assert state['source_updated'] is None


def test_reported_status_is_not_verified_availability_or_alert():
    monitor = PublicSeatMonitor(client_factory=lambda *_: None, clock=lambda: NOW)
    monitor._day = DAY
    monitor._apply(result())
    state = monitor.snapshot()
    assert state['rows'][0]['reported_available']
    assert not state['rows'][0]['available']
    assert not state['alerts']
    assert state['last_checked'] == NOW.isoformat()
    assert state['source_updated'] is None


def test_public_snapshot_expires_and_cannot_carry_to_next_day():
    clock = [NOW]
    monitor = PublicSeatMonitor(client_factory=lambda *_: None, clock=lambda: clock[0])
    monitor._day = DAY
    monitor._apply(result())
    clock[0] += timedelta(minutes=21)
    assert monitor.snapshot()['rows'][0]['stale']
    clock[0] += timedelta(days=1)
    assert monitor.snapshot()['rows'][0]['stale']


def test_public_worker_starts_without_keys_and_stops():
    class Client:
        closed = False
        def fetch(self, *_):
            return result()
        def close(self):
            self.closed = True
    client = Client()
    monitor = PublicSeatMonitor(client_factory=lambda *_: client, clock=lambda: NOW)
    monitor.start(MonitorConfig())
    try:
        wait_phase(monitor, {'monitoring'})
        assert monitor.snapshot()['rows']
    finally:
        monitor.stop()
        monitor._thread.join(2)
    assert client.closed and not monitor.snapshot()['running']


def test_public_stop_discards_inflight_result():
    monitor = PublicSeatMonitor(client_factory=lambda *_: None, clock=lambda: NOW)
    monitor._day = DAY
    monitor.stop()
    monitor._apply(result())
    assert not monitor.snapshot()['rows']
