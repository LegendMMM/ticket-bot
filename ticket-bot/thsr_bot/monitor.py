"""Today's THSR OD seat snapshots from TDX; never enters the booking website.

Schema: https://tdx.transportdata.tw/webapi/File/Swagger/V3/268fc230-2e04-471b-a728-a726167c1cfc
Credentials and OAuth tokens stay in memory. No unauthenticated polling or redirects.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import os
import re
import threading
import time

import httpx

from .core import STATIONS, TAIPEI, minutes, now_taipei

BASE = 'https://tdx.transportdata.tw/api/basic/v2/Rail/THSR'
TOKEN_URL = 'https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token'
POLL_SECONDS = 600
MAX_AGE_SECONDS = 1200
LABELS = {'O': '尚有座位', 'L': '座位有限', 'X': '已無座位', 'unknown': '狀態未知'}


class MonitorError(Exception):
    """A safe user-facing message, never raw HTTP response or credentials."""


class MonitorCancelled(Exception):
    pass


@dataclass(frozen=True)
class MonitorConfig:
    origin: str = '台北'
    destination: str = '左營'
    earliest: str = '00:00'
    latest: str = '23:59'
    train_numbers: str = ''
    cabin: str = 'standard'
    max_minutes: int = 180

    @classmethod
    def defaults(cls):
        return cls()

    def as_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError('設定必須是 JSON 物件')
        values = cls.defaults().as_dict()
        if set(data) - set(values):
            raise ValueError('監控僅支援當天車次，含有不支援的設定欄位')
        values.update(data)
        for key in ('origin', 'destination', 'earliest', 'latest', 'train_numbers', 'cabin'):
            if not isinstance(values[key], str):
                raise ValueError('監控欄位格式錯誤')
            values[key] = values[key].strip()
        if values['origin'] not in STATIONS or values['destination'] not in STATIONS or values['origin'] == values['destination']:
            raise ValueError('請選擇不同的有效起訖站')
        if minutes(values['earliest']) > minutes(values['latest']):
            raise ValueError('最晚出發時間不可早於最早出發時間')
        if values['cabin'] not in ('standard', 'business'):
            raise ValueError('請選擇標準或商務車廂')
        numbers = re.split(r'[,，\s]+', values['train_numbers']) if values['train_numbers'] else []
        if len(numbers) > 20 or any(not re.fullmatch(r'\d{3,4}', x) for x in numbers):
            raise ValueError('車次須為 3–4 位數字，以逗號分隔，最多 20 組')
        values['train_numbers'] = ','.join(dict.fromkeys(x.zfill(4) for x in numbers))
        duration = values['max_minutes']
        if isinstance(duration, bool) or not isinstance(duration, (str, int)) or not re.fullmatch(r'\d+', str(duration)) or not 1 <= int(duration) <= 720:
            raise ValueError('最長執行時間須為 1–720 分鐘')
        values['max_minutes'] = int(duration)
        return cls(**values)


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(TAIPEI) if parsed.tzinfo else None
    except ValueError:
        return None


def fresh_source(value, now):
    stamp = timestamp(value)
    return bool(stamp and stamp.date() == now.date() and now.hour >= 5
                and -120 <= (now - stamp).total_seconds() <= MAX_AGE_SECONDS)


@dataclass
class Observation:
    timetable: list
    seats: dict
    origin_id: str
    destination_id: str


def seat_rows(observation: Observation, config: MonitorConfig, day: str, now):
    seats = observation.seats
    if not isinstance(seats, dict) or not isinstance(seats.get('AvailableSeats'), list):
        raise MonitorError('TDX 座位回應格式不符，無法判定有無座位')
    if seats.get('TrainDate') != day:
        raise MonitorError('TDX 尚未提供本次監控日期的座位資料；不會沿用前一天狀態')
    if not isinstance(observation.timetable, list):
        raise MonitorError('TDX 時刻表格式不符，無法判定班次')
    updated = seats.get('SrcUpdateTime')
    updated = updated if isinstance(updated, str) else None
    is_fresh = fresh_source(updated, now)
    index = {}
    for item in seats['AvailableSeats']:
        if not isinstance(item, dict):
            raise MonitorError('TDX 座位資料格式不符')
        if (item.get('OriginStationID'), item.get('DestinationStationID')) != (observation.origin_id, observation.destination_id):
            continue
        number = str(item.get('TrainNo', '')).zfill(4)
        if number in index:
            raise MonitorError('TDX 回傳重複車次，暫不判定座位')
        index[number] = item
    selected = set(config.train_numbers.split(',')) if config.train_numbers else set()
    rows = []
    seen = set()
    for entry in observation.timetable:
        if not isinstance(entry, dict) or entry.get('TrainDate') != day:
            continue
        origin = entry.get('OriginStopTime', {})
        destination = entry.get('DestinationStopTime', {})
        if not isinstance(origin, dict) or not isinstance(destination, dict):
            continue
        if (origin.get('StationID'), destination.get('StationID')) != (observation.origin_id, observation.destination_id):
            continue
        info = entry.get('DailyTrainInfo', {})
        if not isinstance(info, dict):
            continue
        number = str(info.get('TrainNo', '')).zfill(4)
        depart = origin.get('DepartureTime', '')
        arrive = destination.get('ArrivalTime') or destination.get('DepartureTime', '')
        if not re.fullmatch(r'\d{4}', number) or not isinstance(depart, str) or not isinstance(arrive, str):
            continue
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?', depart) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?', arrive):
            continue
        depart_at = datetime.fromisoformat(f'{day}T{depart}').replace(tzinfo=TAIPEI)
        if depart_at <= now or not config.earliest <= depart[:5] <= config.latest or (selected and number not in selected):
            continue
        if number in seen:
            raise MonitorError('TDX 時刻表出現重複車次，暫不判定座位')
        seen.add(number)
        item = index.get(number, {})
        standard = item.get('StandardSeatStatus', 'unknown')
        business = item.get('BusinessSeatStatus', 'unknown')
        standard = standard if isinstance(standard, str) and standard in LABELS else 'unknown'
        business = business if isinstance(business, str) and business in LABELS else 'unknown'
        code = standard if config.cabin == 'standard' else business
        row = {'train_no': number, 'departure': depart[:5], 'arrival': arrive[:5],
               'standard': standard, 'business': business, 'source_updated': updated,
               'stale': not is_fresh, 'available': is_fresh and code in ('O', 'L'),
               'status': LABELS[code] if is_fresh else '資料過期／尚未更新'}
        rows.append(row)
    return sorted(rows, key=lambda r: (r['departure'], r['train_no']))


class TdxClient:
    def __init__(self, client_id, client_secret, *, transport=None):
        self._id, self._secret = client_id, client_secret
        self._token = None
        self._expires = 0
        self._stations = None
        self._schedule_cache = {}
        self.cancelled = lambda: False
        self._http = httpx.Client(timeout=httpx.Timeout(20, connect=8), follow_redirects=False, transport=transport)

    def close(self):
        self._http.close()

    def _json(self, response):
        if response.status_code in (401, 403):
            raise MonitorError('TDX 授權失敗，請確認 API 金鑰及訂閱權限')
        if response.status_code == 429:
            raise MonitorError('TDX 呼叫額度或頻率已達限制，將延後重試')
        if response.status_code != 200:
            raise MonitorError(f'TDX 暫時無法提供資料（HTTP {response.status_code}）')
        try:
            return response.json()
        except ValueError:
            raise MonitorError('TDX 回傳非 JSON 資料，暫不判定座位') from None

    def _authorize(self):
        if self.cancelled():
            raise MonitorCancelled
        if self._token and time.monotonic() < self._expires:
            return
        body = self._json(self._http.post(TOKEN_URL, data={'grant_type': 'client_credentials', 'client_id': self._id, 'client_secret': self._secret}))
        token = body.get('access_token') if isinstance(body, dict) else None
        ttl = body.get('expires_in') if isinstance(body, dict) else None
        if not isinstance(token, str) or not token or not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 60:
            raise MonitorError('TDX 認證回應無效，請重新設定金鑰')
        self._token, self._expires = token, time.monotonic() + ttl - 60

    def _get(self, path, params):
        self._authorize()
        if self.cancelled():
            raise MonitorCancelled
        response = self._http.get(BASE + path, params=params, headers={'Authorization': f'Bearer {self._token}'})
        if response.status_code == 401:
            self._token = None
            self._authorize()
            if self.cancelled():
                raise MonitorCancelled
            response = self._http.get(BASE + path, params=params, headers={'Authorization': f'Bearer {self._token}'})
        return self._json(response)

    def _list(self, path):
        output = []
        for skip in range(0, 5000, 500):
            chunk = self._get(path, {'$format': 'JSON', '$top': 500, '$skip': skip})
            if not isinstance(chunk, list):
                raise MonitorError('TDX 清單回應格式不符')
            output.extend(chunk)
            if len(chunk) < 500:
                return output
        raise MonitorError('TDX 資料超過可處理範圍，不會使用不完整結果')

    def fetch(self, config, day):
        try:
            if self._stations is None:
                self._stations = self._list('/Station')
            station_map = {}
            for s in self._stations:
                if isinstance(s, dict) and isinstance(s.get('StationName'), dict):
                    name = s['StationName'].get('Zh_tw', '')
                    station_id = s.get('StationID', '')
                    if isinstance(name, str) and isinstance(station_id, str) and re.fullmatch(r'\d{4}', station_id):
                        station_map[name.replace('臺', '台')] = station_id
            if config.origin not in station_map or config.destination not in station_map:
                raise MonitorError('TDX 車站資料未包含選定起訖站')
            origin, destination = station_map[config.origin], station_map[config.destination]
            key = (day, origin, destination)
            cached = self._schedule_cache.get(key)
            if cached is None or time.monotonic() - cached[0] >= 14400:
                table = self._list(f'/DailyTimetable/OD/{origin}/to/{destination}/{day}')
                self._schedule_cache[key] = (time.monotonic(), table)
            else:
                table = cached[1]
            result = None
            merged = []
            for skip in range(0, 5000, 500):
                data = self._get(f'/AvailableSeatStatus/Train/OD/{origin}/to/{destination}/TrainDate/{day}',
                                 {'$format': 'JSON', '$top': 500, '$skip': skip, '$count': 'true'})
                if not isinstance(data, dict) or not isinstance(data.get('AvailableSeats'), list):
                    raise MonitorError('TDX 座位資料格式不符')
                if result is not None and (result.get('SrcUpdateTime'), result.get('TrainDate')) != (data.get('SrcUpdateTime'), data.get('TrainDate')):
                    raise MonitorError('TDX 資料在讀取時更新，等下次重新取得完整快照')
                result = result or data
                merged.extend(data['AvailableSeats'])
                if len(data['AvailableSeats']) < 500:
                    break
            else:
                raise MonitorError('TDX 座位資料超過可處理範圍')
            if isinstance(result.get('Count'), int) and result['Count'] > len(merged):
                raise MonitorError('TDX 座位資料不完整，不會把缺漏車次當成售完')
            return Observation(table, {**result, 'AvailableSeats': merged}, origin, destination)
        except httpx.HTTPError:
            raise MonitorError('TDX 連線失敗或逾時，保留舊資料並標示無法確認') from None


class SeatMonitor:
    requires_credentials = True
    wait_before_five = True
    poll_seconds = POLL_SECONDS

    def __init__(self, *, client_factory=TdxClient, clock=now_taipei):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._factory = client_factory
        self._clock = clock
        self._credentials = (os.environ.get('TDX_CLIENT_ID', '').strip(), os.environ.get('TDX_CLIENT_SECRET', '').strip())
        self._config = MonitorConfig.defaults()
        self._phase, self._message = 'idle', '設定 TDX 金鑰及路線後，即可監控當天座位'
        self._events, self._alerts = deque(maxlen=80), deque(maxlen=50)
        self._alert_id = 0
        self._last_states = {}
        self._accepted_source = self._accepted_signature = None
        self._rows = []
        self._day = None
        self._last_checked = self._source_updated = self._next_check = None
        self._error_count = 0

    def _update(self, phase, message):
        with self._lock:
            if (self._phase, self._message) != (phase, message):
                self._events.append({'time': self._clock().strftime('%H:%M:%S'), 'message': message})
            self._phase, self._message = phase, message

    def snapshot(self):
        with self._lock:
            now = self._clock()
            rows = []
            for row in self._rows:
                row = dict(row)
                if self._day == now.date().isoformat() and row['departure'] <= now.strftime('%H:%M'):
                    continue
                if not fresh_source(row['source_updated'], now) or self._day != now.date().isoformat():
                    row.update(stale=True, available=False, status='資料過期／尚未更新')
                rows.append(row)
            return {'configured': not self.requires_credentials or all(self._credentials), 'phase': self._phase, 'message': self._message,
                    'running': bool(self._thread and self._thread.is_alive()), 'config': self._config.as_dict(),
                    'today': self._day or now.date().isoformat(), 'poll_seconds': self.poll_seconds,
                    'next_check': self._next_check, 'last_checked': self._last_checked, 'source_updated': self._source_updated,
                    'rows': rows, 'events': list(self._events), 'alerts': list(self._alerts), 'error_count': self._error_count}

    def configure(self, client_id, client_secret):
        for value in (client_id, client_secret):
            if not isinstance(value, str) or not value.strip() or len(value) > 512 or any(ord(c) < 32 for c in value):
                raise ValueError('請填入有效的 TDX Client ID 與 Client Secret')
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError('請先停止監控再更換金鑰')
            self._credentials = (client_id.strip(), client_secret.strip())
            self._update('idle', '金鑰已放入本次服務記憶體，尚未驗證；可開始監控')

    def start(self, config):
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError('監控已在執行中')
            if self.requires_credentials and not all(self._credentials):
                raise RuntimeError('尚未設定 TDX API 金鑰，請先在本機填入 Client ID 與 Client Secret')
            self._config = config
            self._day = self._clock().date().isoformat()
            self._rows, self._last_states = [], {}
            self._accepted_source = self._accepted_signature = None
            self._alerts.clear()
            self._events.clear()
            self._last_checked = self._source_updated = self._next_check = None
            self._error_count = 0
            self._stop.clear()
            self._update('starting', '正在取得座位查詢資料')
            self._thread = threading.Thread(target=self._run, daemon=True, name='thsr-seat-monitor')
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._update('stopped', '已要求停止監控，不會繼續發出新查詢')

    def _apply(self, observation):
        now = self._clock()
        rows = seat_rows(observation, self._config, self._day, now)
        with self._lock:
            if self._stop.is_set():
                return
            source = observation.seats.get('SrcUpdateTime')
            stamp = timestamp(source)
            signature = sorted(
                (str(item.get('TrainNo')), str(item.get('StandardSeatStatus')), str(item.get('BusinessSeatStatus')))
                for item in observation.seats['AvailableSeats']
                if item.get('OriginStationID') == observation.origin_id
                and item.get('DestinationStationID') == observation.destination_id
            )
            if stamp is not None and self._accepted_source is not None:
                if stamp < self._accepted_source:
                    raise MonitorError('收到較舊的來源快照，暫時無法確認目前餘位')
                if stamp == self._accepted_source and signature != self._accepted_signature:
                    raise MonitorError('相同來源時間的座位資料不一致，等待下次更新')
            if fresh_source(source, now):
                self._accepted_source, self._accepted_signature = stamp, signature
            self._rows, self._source_updated = rows, source if isinstance(source, str) else None
            self._last_checked = now.isoformat()
            self._error_count = 0
            for row in rows:
                if row['stale']:
                    continue
                number = row['train_no']
                code = row[self._config.cabin]
                if row['available'] and self._last_states.get(number) not in ('O', 'L'):
                    self._alert_id += 1
                    self._alerts.append({'id': self._alert_id, 'time': now.strftime('%H:%M:%S'),
                                         'message': f'{number} 次 {row["departure"]}：{row["status"]}（TDX 參考資料，請至官網確認）'})
                if code != 'unknown':
                    self._last_states[number] = code
            if not fresh_source(self._source_updated, now):
                self._update('waiting_source', '來源資料過期或缺少有效更新時間；目前無法判定有無座位')
            elif not rows:
                self._update('monitoring', '本次沒有符合條件的未出發班次；不代表全部售完')
            else:
                count = sum(r['available'] for r in rows)
                self._update('monitoring', f'已更新 {len(rows)} 班參考資料，其中 {count} 班顯示尚有座位或座位有限')

    def _run(self):
        deadline = time.monotonic() + self._config.max_minutes * 60
        client = None
        try:
            client = self._factory(*self._credentials)
            client.cancelled = self._stop.is_set
            if hasattr(client, 'progress'):
                client.progress = self._update
            while not self._stop.is_set():
                now = self._clock()
                if now.date().isoformat() != self._day or time.monotonic() >= deadline:
                    self._update('complete', '當天監控已結束（跨日或已達執行時間上限）')
                    break
                delay = self.poll_seconds
                try:
                    if self.wait_before_five and now.hour < 5:
                        self._update('waiting_source', '凌晨 00:00–05:00 可能仍是前一天資料，等待當日資料更新')
                    else:
                        self._apply(client.fetch(self._config, self._day))
                except MonitorCancelled:
                    if not self._stop.is_set():
                        self._update('complete', '當天監控已結束（跨日或已達執行時間上限）')
                    break
                except Exception as exc:
                    with self._lock:
                        self._error_count += 1
                        self._last_checked = self._clock().isoformat()
                        self._rows = [{**r, 'stale': True, 'available': False, 'status': '更新失敗／目前無法確認'} for r in self._rows]
                    message = str(exc) if isinstance(exc, MonitorError) else '資料處理發生錯誤，暫時無法判定座位'
                    self._update('error', message)
                    delay = min(self.poll_seconds * 2 ** min(self._error_count - 1, 3), 3600)
                now = self._clock()
                if now.date().isoformat() != self._day:
                    self._update('complete', '當天監控已結束，請重新設定下一天的監控')
                    break
                midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                delay = max(0, min(delay, deadline - time.monotonic(), (midnight - now).total_seconds()))
                with self._lock:
                    self._next_check = (now + timedelta(seconds=delay)).isoformat()
                if self._stop.wait(delay):
                    break
        except Exception:
            self._update('error', '監控初始化失敗，請檢查本機網路設定後重試')
        finally:
            try:
                if client is not None:
                    client.close()
            finally:
                with self._lock:
                    self._next_check = None
                    if self._stop.is_set():
                        self._update('stopped', '已停止監控；頁面保留最後一次資料及更新時間')
