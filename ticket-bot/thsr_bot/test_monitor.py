"""Official-schema fixtures only. No real TDX keys or remote calls."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import threading
import time

import httpx
import pytest

from .core import TAIPEI
from .monitor import MonitorCancelled, MonitorConfig, MonitorError, Observation, SeatMonitor, TdxClient, seat_rows

NOW = datetime(2026, 9, 25, 8, tzinfo=TAIPEI)
DAY = '2026-09-25'


def observation(code='O', updated=None, number='0621', departure='09:00:00'):
    timetable = [{'TrainDate': DAY, 'DailyTrainInfo': {'TrainNo': number},
                  'OriginStopTime': {'StationID': '1000', 'DepartureTime': departure},
                  'DestinationStopTime': {'StationID': '1070', 'ArrivalTime': '10:45:00'}}]
    seats = {'TrainDate': DAY, 'SrcUpdateTime': updated or NOW.isoformat(), 'UpdateTime': NOW.isoformat(),
             'AvailableSeats': [{'TrainNo': number, 'OriginStationID': '1000', 'DestinationStationID': '1070',
                                 'StandardSeatStatus': code, 'BusinessSeatStatus': 'L'}]}
    return Observation(timetable, seats, '1000', '1070')


@pytest.mark.parametrize('bad', [{'origin': '台北', 'destination': '台北'}, {'date': DAY}, {'interval_seconds': 1},
                                  {'train_numbers': '../1234'}, {'cabin': 'free'}, {'earliest': '24:00'},
                                  {'earliest': '20:00', 'latest': '10:00'}, {'max_minutes': True}, {'max_minutes': 721}])
def test_bad_config(bad):
    with pytest.raises(ValueError):
        MonitorConfig.from_dict(bad)


def test_filters_station_direction_number_time_and_cabin():
    source = observation('X')
    config = MonitorConfig.from_dict({'train_numbers': '621，621', 'cabin': 'business'})
    assert config.train_numbers == '0621'
    assert seat_rows(source, config, DAY, NOW)[0]['available']
    assert not seat_rows(source, MonitorConfig(), DAY, NOW)[0]['available']
    assert seat_rows(source, MonitorConfig(earliest='09:01'), DAY, NOW) == []
    assert seat_rows(source, MonitorConfig(train_numbers='0623'), DAY, NOW) == []
    source.timetable[0]['OriginStopTime']['StationID'] = '1070'
    assert seat_rows(source, config, DAY, NOW) == []


@pytest.mark.parametrize('stamp', [(NOW-timedelta(minutes=21)).isoformat(), (NOW-timedelta(days=1)).isoformat(),
                                  (NOW+timedelta(minutes=3)).isoformat(), 'not-a-date', '2026-09-25T08:00:00', 123])
def test_old_missing_or_invalid_source_never_alerts_available(stamp):
    source = observation(updated=stamp)
    row = seat_rows(source, MonitorConfig(), DAY, NOW)[0]
    assert row['stale'] and not row['available']


def test_platform_update_does_not_hide_stale_source():
    source = observation()
    del source.seats['SrcUpdateTime']
    assert not seat_rows(source, MonitorConfig(), DAY, NOW)[0]['available']


def test_no_data_unknown_status_and_other_od_are_not_soldout():
    for change in ('missing', 'new_status', 'other_od'):
        source = observation()
        if change == 'missing':
            source.seats['AvailableSeats'] = []
        elif change == 'new_status':
            source.seats['AvailableSeats'][0]['StandardSeatStatus'] = '?'
        else:
            source.seats['AvailableSeats'][0]['DestinationStationID'] = '1040'
        row = seat_rows(source, MonitorConfig(), DAY, NOW)[0]
        assert row['status'] == '狀態未知' and not row['available']


def test_previous_day_and_duplicate_rows_fail_closed():
    source = observation()
    source.seats['TrainDate'] = '2026-09-24'
    with pytest.raises(MonitorError):
        seat_rows(source, MonitorConfig(), DAY, NOW)
    source = observation()
    source.seats['AvailableSeats'] *= 2
    with pytest.raises(MonitorError):
        seat_rows(source, MonitorConfig(), DAY, NOW)


def test_passed_departure_and_midnight_do_not_create_available_result():
    assert seat_rows(observation(departure='07:59'), MonitorConfig(), DAY, NOW) == []
    midnight = NOW.replace(hour=1)
    row = seat_rows(observation(updated=midnight.isoformat()), MonitorConfig(), DAY, midnight)[0]
    assert row['stale'] and not row['available']


def make_monitor(**kwargs):
    m = SeatMonitor(clock=kwargs.pop('clock', lambda: NOW), **kwargs)
    m._credentials = ('', '')
    return m


def test_missing_credentials_never_starts_or_calls_network():
    m = make_monitor(client_factory=lambda *_: pytest.fail('No network permitted'))
    with pytest.raises(RuntimeError, match='金鑰'):
        m.start(MonitorConfig())
    assert not m.snapshot()['running']
    m.configure('local-test-id', 'local-test-secret')
    encoded = json.dumps(m.snapshot())
    assert m.snapshot()['configured']
    assert 'local-test-id' not in encoded and 'local-test-secret' not in encoded


def test_alert_initial_available_and_soldout_to_available_only_once():
    m = make_monitor()
    m._day = DAY
    m._apply(observation(updated=(NOW-timedelta(minutes=3)).isoformat()))
    assert len(m.snapshot()['alerts']) == 1
    m._apply(observation(updated=(NOW-timedelta(minutes=3)).isoformat()))
    m._apply(observation('L', updated=(NOW-timedelta(minutes=2)).isoformat()))
    assert len(m.snapshot()['alerts']) == 1
    m._apply(observation('X', updated=(NOW-timedelta(minutes=1)).isoformat()))
    m._apply(observation('O'))
    assert len(m.snapshot()['alerts']) == 2


@pytest.mark.parametrize('minutes', [0, 5])
def test_regressing_or_conflicting_snapshot_cannot_report_release(minutes):
    m = make_monitor()
    m._day = DAY
    m._apply(observation('X'))
    with pytest.raises(MonitorError):
        m._apply(observation('O', updated=(NOW-timedelta(minutes=minutes)).isoformat()))
    assert not m.snapshot()['alerts']
    assert not m.snapshot()['rows'][0]['available']


def test_missing_source_does_not_reset_last_accepted_timestamp():
    m = make_monitor()
    m._day = DAY
    m._apply(observation('X'))
    missing = observation()
    missing.seats.pop('SrcUpdateTime')
    m._apply(missing)
    with pytest.raises(MonitorError):
        m._apply(observation(updated=(NOW-timedelta(minutes=5)).isoformat()))
    assert not m.snapshot()['alerts']


def test_stale_snapshot_has_no_alert_and_ages_while_stopped():
    clock = [NOW]
    m = make_monitor(clock=lambda: clock[0])
    m._day = DAY
    m._apply(observation(updated=(NOW-timedelta(minutes=30)).isoformat()))
    assert not m.snapshot()['alerts']
    m._apply(observation())
    clock[0] += timedelta(minutes=21)
    assert m.snapshot()['rows'][0]['stale']
    assert not m.snapshot()['rows'][0]['available']
    clock[0] = NOW.replace(hour=9)
    assert not m.snapshot()['rows']


class FakeClient:
    def __init__(self, *args):
        self.calls = 0
        self.closed = False

    def fetch(self, config, day):
        self.calls += 1
        return observation()

    def close(self):
        self.closed = True


def wait_phase(m, phases):
    until = time.monotonic()+2
    while time.monotonic() < until:
        if m.snapshot()['phase'] in phases:
            return
        time.sleep(.01)
    raise AssertionError(m.snapshot())


def test_worker_polls_at_ten_minutes_and_stop_is_interruptible():
    client = FakeClient()
    m = make_monitor(client_factory=lambda *_: client)
    m.configure('id', 'secret')
    m.start(MonitorConfig())
    try:
        wait_phase(m, {'monitoring'})
        with pytest.raises(RuntimeError):
            m.start(MonitorConfig())
        with pytest.raises(RuntimeError):
            m.configure('new', 'new')
        assert client.calls == 1
        # Wait for next-check publication without waiting for an actual poll.
        for _ in range(100):
            if m.snapshot()['next_check']:
                break
            time.sleep(.001)
        assert m.snapshot()['next_check'] == (NOW+timedelta(seconds=600)).isoformat()
    finally:
        m.stop()
        m._thread.join(2)
    assert client.closed and not m.snapshot()['running']


def test_stop_inflight_discards_result_and_never_alerts():
    entered, release = threading.Event(), threading.Event()
    class Slow(FakeClient):
        def fetch(self, *args):
            entered.set()
            release.wait(2)
            return observation()
    m = make_monitor(client_factory=Slow)
    m.configure('id', 'secret')
    m.start(MonitorConfig())
    assert entered.wait(1)
    m.stop()
    release.set()
    m._thread.join(2)
    assert not m.snapshot()['alerts'] and not m.snapshot()['rows']


def test_error_sanitized_and_previous_rows_not_available():
    class Broken(FakeClient):
        def fetch(self, *args):
            raise RuntimeError('secret=do-not-show')
    m = make_monitor(client_factory=Broken)
    m.configure('id', 'secret')
    m.start(MonitorConfig())
    try:
        wait_phase(m, {'error'})
        assert 'do-not-show' not in json.dumps(m.snapshot())
        assert m.snapshot()['error_count'] == 1
    finally:
        m.stop()
        m._thread.join(2)


def tdx_transport(requests, overrides=None):
    def handler(request):
        requests.append(request)
        path = request.url.path
        if overrides:
            custom = overrides(request)
            if custom is not None:
                return custom
        if path.endswith('/token'):
            return httpx.Response(200, json={'access_token': 'private-access-token', 'expires_in': 3600})
        assert request.headers['Authorization'] == 'Bearer private-access-token'
        assert request.url.params['$top'] == '500'
        if path.endswith('/Station'):
            return httpx.Response(200, json=[{'StationID': '1000', 'StationName': {'Zh_tw': '臺北'}},
                                           {'StationID': '1070', 'StationName': {'Zh_tw': '左營'}}])
        if '/DailyTimetable/' in path:
            return httpx.Response(200, json=observation().timetable)
        assert '/AvailableSeatStatus/Train/OD/1000/to/1070/TrainDate/2026-09-25' in path
        return httpx.Response(200, json=observation().seats)
    return httpx.MockTransport(handler)


def test_tdx_oauth_cache_station_ids_timetable_cache_and_od_schema():
    requests = []
    c = TdxClient('test-client', 'test-secret', transport=tdx_transport(requests))
    try:
        first = c.fetch(MonitorConfig(), DAY)
        c.fetch(MonitorConfig(), DAY)
        assert len(requests) == 5  # OAuth, stations, timetable, seats, seats.
        assert first.origin_id == '1000' and first.destination_id == '1070'
        assert seat_rows(first, MonitorConfig(), DAY, NOW)[0]['available']
        assert b'test-secret' in requests[0].content
        assert all('test-secret' not in str(r.url) for r in requests)
    finally:
        c.close()


@pytest.mark.parametrize('status', [401, 403, 429, 500, 302])
def test_tdx_rejects_errors_without_leaking_response(status):
    def override(request):
        return httpx.Response(status, text='test-secret private-access-token', headers={'Location': 'https://evil.invalid'})
    c = TdxClient('id', 'secret', transport=tdx_transport([], override))
    try:
        with pytest.raises(MonitorError) as error:
            c.fetch(MonitorConfig(), DAY)
        assert 'test-secret' not in str(error.value) and 'private-access-token' not in str(error.value)
    finally:
        c.close()


def test_cancellation_stops_between_tdx_requests():
    requests = []
    c = TdxClient('id', 'secret', transport=tdx_transport(requests))
    c.cancelled = lambda: len(requests) >= 1
    try:
        with pytest.raises(MonitorCancelled):
            c.fetch(MonitorConfig(), DAY)
        assert len(requests) == 1
    finally:
        c.close()


def test_truncated_seat_response_never_claims_complete():
    def override(request):
        if '/AvailableSeatStatus/' in request.url.path:
            data = deepcopy(observation().seats)
            data['Count'] = 100
            return httpx.Response(200, json=data)
    c = TdxClient('id', 'secret', transport=tdx_transport([], override))
    try:
        with pytest.raises(MonitorError, match='不完整'):
            c.fetch(MonitorConfig(), DAY)
    finally:
        c.close()
